"""Tests for bounded, grouped health read projections."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

pytestmark = pytest.mark.usefixtures("archived_health_catalog")

from td_health_evaluator import evaluate_observation
from td_health_manifest import load_health_manifest
from td_health_observation_model import (
    Completeness,
    DeviceSample,
    FindingRank,
    HealthStatus,
    MetricSample,
    RelationshipSample,
    SourceEvidence,
)
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_comparison import Compatibility
from td_health_policy import load_health_policy
from td_health_read import HealthCorruptStoreError, ROSTER_TABLE_FIELDS, TDHealthReadService
from td_health_roster import RosterFact
from td_health_roster_mutation import set_cli_roster_device
from td_health_sqlite import SQLiteHealthStore
from test_td_health_sqlite import _result


def test_assessment_projection_groups_losslessly_and_resolves_labels(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    store.save_processing_result(observation, assessment)
    (tmp_path / "td-static-extaddr-device-label.json").write_text(
        json.dumps([
            {"extAddress": "8672766ae0578187", "deviceLabel": "Office Router"}
        ]),
        encoding="utf-8",
    )

    result = TDHealthReadService(tmp_path).assessment(
        dataset_id="otbr_cli_diagnostics_fetch", grouped=True
    )

    assert result is not None
    assert result["schemaVersion"] == 2
    assert result["evaluatorVersion"] == "snapshot-test"
    assert result["profileId"] == "profile-test"
    assert result["assessmentId"] == assessment.assessment_id
    assert result["findingCount"] == len(assessment.findings)
    assert sum(group["count"] for group in result["findingGroups"]) == len(
        assessment.findings
    )
    for group in result["findingGroups"]:
        assert len(group["endpoints"]) == len(group["deviceIds"])

    device = TDHealthReadService(tmp_path).device(
        assessment_id=assessment.assessment_id,
        device_id="extaddr:8672766ae0578187",
    )
    assert device is not None
    assert device["displayName"] == "Office Router"
    assert device["deviceId"] == "extaddr:8672766ae0578187"
    assert "device_id" not in device


def test_identifier_cutover_retains_original_summary_without_stitching_current_history(tmp_path):
    from td_health_manifest import HealthManifestError

    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    observation = replace(observation, dataset_id="otbr_cli_networkdiag_fetch_all")
    store.save_processing_result(observation, assessment)
    service = TDHealthReadService(tmp_path)
    original = service.assessment(dataset_id="otbr_cli_networkdiag_fetch_all")
    assert original["datasetId"] == "otbr_cli_networkdiag_fetch_all"
    assert original["assessmentId"] == assessment.assessment_id
    assert service.assessment(dataset_id="otbr_cli_diagnostics_fetch") is None
    assert service.assessment(assessment_id=assessment.assessment_id)["datasetId"] == observation.dataset_id
    with pytest.raises(HealthManifestError):
        load_health_manifest().dataset("otbr_cli_networkdiag_fetch_all")

def test_reprocessing_snapshot_counts_preserves_prior_assessment_and_projection(
    tmp_path,
) -> None:
    observation, _ = _result()
    metric = MetricSample(
        observation.devices[0].device_id,
        "parentChanges",
        6,
        "count",
        None,
        "snapshot.json",
    )
    second_device_id = "extaddr:1122334455667788"
    observation = replace(
        observation,
        devices=observation.devices + (
            DeviceSample(
                second_device_id,
                "1122334455667788",
                "router",
                None,
                False,
                ("snapshot.json",),
            ),
        ),
        relationships=(
            RelationshipSample(
                "link:child",
                "parent-child",
                observation.devices[0].device_id,
                second_device_id,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                observation.devices[0].device_id,
                ("snapshot.json",),
                5,
            ),
        ),
        metrics=(metric,),
    )
    profile = load_health_manifest().dataset(
        "otbr_cli_topology_mdns"
    ).health_profile
    current = evaluate_observation(
        observation, load_health_policy(), profile=profile
    )
    current_finding = next(
        finding
        for finding in current.findings
        if finding.rule_id == "device.parentChanges"
    )
    legacy_finding = replace(
        current_finding,
        status=HealthStatus.UNKNOWN,
        rank=FindingRank.INFO,
        summary="Legacy evidence-only counter finding.",
    )
    current_queue_finding = next(
        finding
        for finding in current.findings
        if finding.rule_id == "relationship.queued-messages"
    )
    legacy_queue_evidence = {
        key: value
        for key, value in current_queue_finding.evidence.items()
        if key not in {"band", "thresholds"}
    }
    legacy_queue_evidence["materiality"] = "informational"
    legacy_queue_finding = replace(
        current_queue_finding,
        status=HealthStatus.UNKNOWN,
        rank=FindingRank.INFO,
        summary="Legacy informational queue evidence.",
        evidence=legacy_queue_evidence,
    )
    legacy = replace(
        current,
        assessment_id="assessment:legacy-snapshot-v10",
        policy_digest="legacy-policy-digest",
        evaluator_version="snapshot-v10",
        status=HealthStatus.UNKNOWN,
        findings=tuple(
            legacy_finding if finding is current_finding
            else legacy_queue_finding if finding is current_queue_finding
            else finding
            for finding in current.findings
        ),
    )

    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    store.save_processing_result(observation, legacy)
    store.save_processing_result(observation, current)
    service = TDHealthReadService(tmp_path)
    old_projection = service.assessment(
        assessment_id=legacy.assessment_id, grouped=False
    )
    current_projection = service.assessment(
        assessment_id=current.assessment_id, grouped=False
    )
    current_groups = service.assessment(
        assessment_id=current.assessment_id, grouped=True
    )

    assert legacy.assessment_id != current.assessment_id
    assert old_projection is not None
    assert current_projection is not None
    assert old_projection["evaluatorVersion"] == "snapshot-v10"
    assert current_projection["evaluatorVersion"] == "snapshot-v14"
    assert next(
        finding for finding in old_projection["findings"]
        if finding["ruleId"] == "device.parentChanges"
    )["status"] == "unknown"
    old_queue_projection = next(
        finding for finding in old_projection["findings"]
        if finding["ruleId"] == "relationship.queued-messages"
    )
    assert old_queue_projection["status"] == "unknown"
    assert old_queue_projection["materiality"] == "informational"
    old_groups = service.assessment(
        assessment_id=legacy.assessment_id, grouped=True
    )
    old_queue_group = next(
        item for item in old_groups["findingGroups"]
        if item["ruleId"] == "relationship.queued-messages"
    )
    assert old_queue_group["status"] == "unknown"
    assert old_queue_group["findings"][0]["materiality"] == "informational"
    current_finding_projection = next(
        finding for finding in current_projection["findings"]
        if finding["ruleId"] == "device.parentChanges"
    )
    assert current_finding_projection["status"] == "moderate"
    assert current_finding_projection["evidence"]["band"] == "high"
    group = next(
        item for item in current_groups["findingGroups"]
        if item["ruleId"] == "device.parentChanges"
    )
    assert group["status"] == "moderate"
    assert group["findings"][0]["evidence"]["band"] == "high"
    current_queue_projection = next(
        finding for finding in current_projection["findings"]
        if finding["ruleId"] == "relationship.queued-messages"
    )
    assert current_queue_projection["status"] == "moderate"
    assert current_queue_projection["materiality"] == "relationship"
    assert current_queue_projection["evidence"]["band"] == "high"


def test_comparison_endpoint_pages_and_query_only_pair_projection(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    store.save_processing_result(before, before_assessment)
    store.save_processing_result(after, after_assessment)
    service = TDHealthReadService(tmp_path)

    after_page = service.comparison_endpoints(
        network_id=after.network_id, dataset_id=after.dataset_id,
        side="after", limit=1, offset=0,
    )
    assert after_page["items"][0]["assessmentId"] == after_assessment.assessment_id
    assert after_page["defaultAfter"]["assessmentId"] == after_assessment.assessment_id
    assert after_page["defaultBefore"]["assessmentId"] == before_assessment.assessment_id
    assert after_page["navigation"]["selectedAssessmentId"] == after_assessment.assessment_id
    assert after_page["navigation"]["older"]["assessmentId"] == before_assessment.assessment_id
    assert after_page["navigation"]["newer"] is None
    pinned_page = service.comparison_endpoints(
        network_id=after.network_id, dataset_id=after.dataset_id,
        side="after", limit=1, offset=0,
        selected_assessment_id=before_assessment.assessment_id,
    )
    assert pinned_page["navigation"]["selectedAssessmentId"] == before_assessment.assessment_id
    assert pinned_page["navigation"]["newer"]["assessmentId"] == after_assessment.assessment_id
    assert pinned_page["navigation"]["older"] is None
    before_page = service.comparison_endpoints(
        network_id=after.network_id, dataset_id=after.dataset_id, side="before",
        after_assessment_id=after_assessment.assessment_id, limit=25, offset=0,
    )
    assert before_page["total"] == 1
    assert before_page["predecessor"]["assessmentId"] == before_assessment.assessment_id

    query = {
        "network_id": after.network_id,
        "dataset_id": after.dataset_id,
        "before_assessment_id": before_assessment.assessment_id,
        "after_assessment_id": after_assessment.assessment_id,
        "limit": 25,
        "offset": 0,
        "scope": "all",
        "result": "all",
    }
    stored = service.comparison_pair(**query)
    assert stored is not None and stored["origin"] == "stored"
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM comparison_items")
        connection.execute("DELETE FROM comparisons")
        connection.commit()
        before_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM comparisons), "
            "(SELECT COUNT(*) FROM comparison_items)"
        ).fetchone()

    derived = service.comparison_pair(**query)
    assert derived is not None and derived["origin"] == "derived"
    assert derived["createdAt"] is None
    assert {
        key: value for key, value in stored.items() if key not in {"origin", "createdAt"}
    } == {
        key: value for key, value in derived.items() if key not in {"origin", "createdAt"}
    }
    with closing(sqlite3.connect(store.path)) as connection, connection:
        after_counts = connection.execute(
            "SELECT (SELECT COUNT(*) FROM comparisons), "
            "(SELECT COUNT(*) FROM comparison_items)"
        ).fetchone()
    assert after_counts == before_counts == (0, 0)


def test_comparison_labels_batch_current_roster_and_disambiguate_candidates(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    observation = replace(
        observation, observed_at=now.isoformat(), ingested_at=now.isoformat(),
    )
    store.save_processing_result(observation, assessment)
    expected_ids = (
        "extaddr:8672766ae0578187",
        "extaddr:0000000000000001",
    )
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.executemany(
            """INSERT INTO expected_devices(network_id, device_id, label, roster_state)
               VALUES (?, ?, ?, 'expected')""",
            [
                (observation.network_id, device_id, "Expected duplicate")
                for device_id in expected_ids
            ],
        )

    static_ids = (
        "extaddr:0000000000000002",
        "extaddr:0000000000000003",
    )
    static_id = "extaddr:0000000000000004"
    stale_id = "extaddr:0000000000000005"
    conflicted_id = "extaddr:0000000000000006"
    stale_expected_id = "extaddr:000000000000000a"
    conflicted_unlabeled_id = "extaddr:000000000000000c"
    fresh_ids = (
        "extaddr:0000000000000007",
        "extaddr:0000000000000008",
    )
    static_map = {
        device_id.removeprefix("extaddr:"): "Static duplicate"
        for device_id in static_ids
    }
    static_map[static_id.removeprefix("extaddr:")] = "Static preferred"
    static_map[conflicted_id.removeprefix("extaddr:")] = "Static over conflict"
    (tmp_path / "td-static-extaddr-device-label.json").write_text(
        json.dumps([
            {"extAddress": address, "deviceLabel": label}
            for address, label in static_map.items()
        ]),
        encoding="utf-8",
    )
    policy = load_health_manifest().roster_policy
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            """INSERT INTO expected_devices(network_id, device_id, label, roster_state)
               VALUES (?, ?, 'Expected over stale', 'expected')""",
            (observation.network_id, stale_expected_id),
        )
        for device_id, label, age, conflict in (
            (stale_id, "Stale observed", timedelta(days=180), "none"),
            (stale_expected_id, "Stale with expected", timedelta(days=180), "none"),
            (conflicted_id, "Conflicted observed", timedelta(0), "cross-source"),
            (conflicted_unlabeled_id, "Conflicted without preferred label",
             timedelta(0), "cross-source"),
            (fresh_ids[0], "Fresh duplicate", timedelta(0), "none"),
            (fresh_ids[1], "Fresh duplicate", timedelta(0), "none"),
        ):
            observed_at = (now - age).isoformat()
            connection.execute(
                """INSERT INTO device_last_known
                   (network_id, device_id, field_key, value_json, value_class, source_file,
                    observation_id, source_observed_at, roster_policy_digest, source_rank,
                    confidence, conflict_state)
                   VALUES (?, ?, 'deviceLabel', ?, 'transient', 'snapshot.json',
                           ?, ?, ?, 3, 'high', ?)""",
                (
                    observation.network_id, device_id, json.dumps(label),
                    observation.observation_id, observed_at, policy.digest, conflict,
                ),
            )

    service = TDHealthReadService(tmp_path)
    original_batch_read = service.store.roster_device_rows
    batch_calls = []

    def record_batch_read(**kwargs):
        batch_calls.append(kwargs)
        return original_batch_read(**kwargs)

    service.store.roster_device_rows = record_batch_read
    requested_ids = [
        *expected_ids, *static_ids, static_id, stale_id, conflicted_id,
        stale_expected_id, conflicted_unlabeled_id, *fresh_ids,
        expected_ids[0], "extaddr:0000000000000009",
    ]
    labels = service._resolve_comparison_device_labels(
        network_id=observation.network_id, device_ids=requested_ids,
    )

    assert batch_calls == [{
        "network_id": observation.network_id,
        "device_ids": list(dict.fromkeys(requested_ids)),
    }]
    for device_id in expected_ids:
        assert labels[device_id] == (
            f"Expected duplicate · {device_id[-8:]} (duplicate label)"
        )
    for device_id in static_ids:
        assert labels[device_id] == (
            f"Static duplicate · {device_id[-8:]} (duplicate label)"
        )
    assert labels[static_id] == "Static preferred"
    assert labels[conflicted_id] == "Static over conflict"
    assert labels[stale_expected_id] == "Expected over stale"
    for device_id in fresh_ids:
        assert labels[device_id] == (
            f"Fresh duplicate · {device_id[-8:]} (duplicate label)"
        )
    assert stale_id not in labels
    assert conflicted_unlabeled_id not in labels
    assert "extaddr:0000000000000009" not in labels


def test_stored_legacy_and_derived_comparisons_annotate_only_returned_page(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    subject_id = "extaddr:8672766ae0578187"
    old_parent = "extaddr:0000000000000010"
    new_parent = "extaddr:0000000000000011"
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    parent_devices = tuple(DeviceSample(
        device_id, device_id.removeprefix("extaddr:"), "router", None, False,
        ("snapshot.json",),
    ) for device_id in (old_parent, new_parent))
    before = replace(before, devices=before.devices + parent_devices)
    after = replace(after, devices=after.devices + parent_devices)
    before = replace(before, relationships=(RelationshipSample(
        "link:old-parent", "parent-child", old_parent, subject_id,
        None, None, None, None, None, None, None, subject_id,
        ("snapshot.json",),
    ),))
    after = replace(after, relationships=(RelationshipSample(
        "link:new-parent", "parent-child", new_parent, subject_id,
        None, None, None, None, None, None, None, subject_id,
        ("snapshot.json",),
    ),))
    store.save_processing_result(before, before_assessment)
    store.save_processing_result(after, after_assessment)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.executemany(
            """INSERT INTO expected_devices(network_id, device_id, label, roster_state)
               VALUES (?, ?, ?, 'expected')""",
            [
                (before.network_id, subject_id, "Child device"),
                (before.network_id, old_parent, "Old parent"),
            ],
        )
    (tmp_path / "td-static-extaddr-device-label.json").write_text(
        json.dumps([{"extAddress": new_parent.removeprefix("extaddr:"),
                     "deviceLabel": "New parent"}]),
        encoding="utf-8",
    )
    service = TDHealthReadService(tmp_path)
    resolve = service._resolve_comparison_device_labels
    resolver_calls = []

    def capture_resolver(**kwargs):
        resolver_calls.append(kwargs)
        return resolve(**kwargs)

    service._resolve_comparison_device_labels = capture_resolver
    query = {
        "network_id": before.network_id,
        "dataset_id": before.dataset_id,
        "before_assessment_id": before_assessment.assessment_id,
        "after_assessment_id": after_assessment.assessment_id,
        "limit": 100,
        "offset": 0,
        "scope": "all",
        "result": "all",
    }
    stored = service.comparison_pair(**query)
    assert stored is not None and stored["origin"] == "stored"
    assert {
        item["relationshipType"] for item in stored["items"]
        if item["itemKind"] == "relationship-change"
    } == {"parent-child"}
    parent_item = next(item for item in stored["items"] if item["metric"] == "parent")
    assert parent_item["subjectId"] == subject_id
    assert parent_item["subjectDisplayLabel"] == "Child device"
    assert parent_item["beforeValue"] == old_parent
    assert parent_item["afterValue"] == new_parent
    assert parent_item["beforeDeviceDisplayLabel"] == "Old parent"
    assert parent_item["afterDeviceDisplayLabel"] == "New parent"
    full_page_ids = list(dict.fromkeys(
        value for item in stored["items"] if item["scope"] == "device"
        for value in (
            item["subjectId"],
            *(item[side] for side in ("beforeValue", "afterValue")
              if item["metric"] == "parent"),
        )
        if TDHealthReadService._canonical_comparison_extaddr(value)
    ))
    assert len(resolver_calls) == 1
    assert resolver_calls[0]["network_id"] == before.network_id
    assert set(resolver_calls[0]["device_ids"]) == set(full_page_ids)

    legacy = service.comparison(
        comparison_id=stored["comparisonId"], limit=100, offset=0,
    )
    assert legacy is not None
    assert {
        item["relationshipType"] for item in legacy["items"]
        if item["itemKind"] == "relationship-change"
    } == {"parent-child"}
    legacy_parent = next(item for item in legacy["items"] if item["metric"] == "parent")
    assert legacy_parent["subjectDisplayLabel"] == "Child device"
    assert legacy_parent["beforeDeviceDisplayLabel"] == "Old parent"
    assert legacy_parent["afterDeviceDisplayLabel"] == "New parent"
    assert len(resolver_calls) == 2

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM comparison_items")
        connection.execute("DELETE FROM comparisons")
        connection.commit()
    derived = service.comparison_pair(**query)
    assert derived is not None and derived["origin"] == "derived"
    assert {
        item["relationshipType"] for item in derived["items"]
        if item["itemKind"] == "relationship-change"
    } == {"parent-child"}
    derived_parent = next(item for item in derived["items"] if item["metric"] == "parent")
    assert {
        key: derived_parent[key]
        for key in (
            "subjectId", "subjectDisplayLabel", "beforeValue", "beforeDeviceDisplayLabel",
            "afterValue", "afterDeviceDisplayLabel",
        )
    } == {
        key: parent_item[key]
        for key in (
            "subjectId", "subjectDisplayLabel", "beforeValue", "beforeDeviceDisplayLabel",
            "afterValue", "afterDeviceDisplayLabel",
        )
    }
    assert len(resolver_calls) == 3

    paged = service.comparison_pair(**{**query, "limit": 1})
    assert paged is not None and len(paged["items"]) == 1
    global_ids = TDHealthReadService._comparison_subject_device_ids([
        {"scope": item["scope"], "subject_id": item["subjectId"]}
        for item in derived["items"]
    ])
    assert resolver_calls[-1]["network_id"] == before.network_id
    assert set(resolver_calls[-1]["device_ids"]) == set(global_ids)


def test_comparison_relationship_endpoints_use_roster_or_static_device_labels(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    store.save_processing_result(observation, assessment)
    roster_device_id = observation.devices[0].device_id
    static_device_id = "extaddr:0000000000000011"
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            """INSERT INTO expected_devices(network_id, device_id, label, roster_state)
               VALUES (?, ?, ?, 'expected')""",
            (observation.network_id, roster_device_id, "Hallway sensor"),
        )
    (tmp_path / "td-static-extaddr-device-label.json").write_text(
        json.dumps([{
            "extAddress": static_device_id.removeprefix("extaddr:"),
            "deviceLabel": "Kitchen sensor",
        }]),
        encoding="utf-8",
    )
    relationship_id = f"link:{roster_device_id}->{static_device_id}"
    item = {"scope": "relationship", "subjectId": relationship_id}

    TDHealthReadService(tmp_path)._annotate_comparison_items(
        [item], network_id=observation.network_id,
    )

    assert item["subjectDeviceDisplayLabels"] == {
        roster_device_id: "Hallway sensor",
        static_device_id: "Kitchen sensor",
    }


def test_comparison_search_and_order_are_global_for_stored_and_derived_rows(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    child_id = before.devices[0].device_id
    old_parent = "extaddr:0000000000000010"
    new_parent = "extaddr:0000000000000011"
    parent_devices = tuple(DeviceSample(
        device_id, device_id.removeprefix("extaddr:"), "router", None, False,
        ("snapshot.json",),
    ) for device_id in (old_parent, new_parent))
    before = replace(
        before,
        devices=before.devices + parent_devices,
        relationships=(RelationshipSample(
            "link:old-parent", "parent-child", old_parent, child_id,
            None, None, None, None, None, None, None, child_id,
            ("snapshot.json",),
        ),),
    )
    after = replace(
        after,
        devices=after.devices + parent_devices,
        relationships=(RelationshipSample(
            "link:new-parent", "parent-child", new_parent, child_id,
            None, None, None, None, None, None, None, child_id,
            ("snapshot.json",),
        ),),
    )
    store.save_processing_result(before, before_assessment)
    store.save_processing_result(after, after_assessment)
    (tmp_path / "td-static-extaddr-device-label.json").write_text("[]", encoding="utf-8")
    service = TDHealthReadService(tmp_path)
    device_ids = [f"extaddr:{0x100 + index:016x}" for index in range(125)]
    late_endpoint = "extaddr:0000000000000200"
    other_endpoint = "extaddr:0000000000000201"
    relationship_id = f"link:{late_endpoint}->{other_endpoint}"
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.row_factory = sqlite3.Row
        comparison_id = connection.execute(
            "SELECT comparison_id FROM comparisons LIMIT 1"
        ).fetchone()["comparison_id"]
        columns = [
            row["name"] for row in connection.execute(
                "PRAGMA table_info(comparison_items)"
            )
        ]
        base_device = dict(connection.execute(
            """SELECT * FROM comparison_items
               WHERE comparison_id=? AND scope='device' LIMIT 1""",
            (comparison_id,),
        ).fetchone())
        base_relationship = dict(connection.execute(
            """SELECT * FROM comparison_items
               WHERE comparison_id=? AND scope='relationship' LIMIT 1""",
            (comparison_id,),
        ).fetchone())
        for index, device_id in enumerate(device_ids):
            item = dict(base_device)
            item.update({
                "item_id": f"item:test-device-{index:02d}",
                "scope": "device",
                "subject_id": device_id,
                "item_kind": "categorical-transition",
                "metric": "role",
                "before_json": json.dumps("router"),
                "after_json": json.dumps("leader"),
                "delta_json": json.dumps(None),
                "direction": None,
                "change": "unknown" if index == 124 else "changed",
                "comparable": 0 if index == 124 else 1,
                "primary_reason": "endpoint-incomplete" if index == 124 else None,
                "reasons_json": json.dumps(
                    ["endpoint-incomplete"] if index == 124 else []
                ),
                "before_device_id": device_id,
                "after_device_id": device_id,
            })
            connection.execute(
                f"INSERT INTO comparison_items ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                [item[column] for column in columns],
            )
        relationship = dict(base_relationship)
        relationship.update({
            "item_id": "item:test-late-relationship",
            "scope": "relationship",
            "subject_id": relationship_id,
            "item_kind": "relationship-change",
            "metric": "parent-child",
            "before_json": json.dumps(True),
            "after_json": json.dumps(True),
            "delta_json": json.dumps(None),
            "direction": None,
            "change": "changed",
            "comparable": 1,
            "primary_reason": None,
            "reasons_json": "[]",
            "sample_count": 2,
            "before_relationship_id": relationship_id,
            "after_relationship_id": relationship_id,
        })
        if "relationship_type" in columns:
            relationship["relationship_type"] = "parent-child"
        connection.execute(
            f"INSERT INTO comparison_items ({', '.join(columns)}) "
            f"VALUES ({', '.join('?' for _ in columns)})",
            [relationship[column] for column in columns],
        )
        connection.executemany(
            """INSERT INTO expected_devices(network_id, device_id, label, roster_state)
               VALUES (?, ?, ?, 'expected')""",
            [
                (before.network_id, device_id, f"Room {124 - index:03d}")
                for index, device_id in enumerate(device_ids)
            ] + [
                (before.network_id, late_endpoint, "Late Search Endpoint"),
                (before.network_id, other_endpoint, "Other endpoint"),
            ],
        )
        connection.execute(
            """UPDATE comparisons SET item_count=(
                   SELECT COUNT(*) FROM comparison_items WHERE comparison_id=?
               ) WHERE comparison_id=?""",
            (comparison_id, comparison_id),
        )
        connection.commit()

    stored_first = service.comparison(
        comparison_id=comparison_id, limit=25, offset=0, scope="device",
        result="all", q="Room", sort="subject", direction="ascending",
    )
    stored_second = service.comparison(
        comparison_id=comparison_id, limit=25, offset=25, scope="device",
        result="all", q="Room", sort="subject", direction="ascending",
    )
    assert stored_first is not None and stored_second is not None
    assert stored_first["filteredItemCount"] == 125
    assert [item["subjectId"] for item in stored_first["items"]] == device_ids[:25]
    assert [item["subjectId"] for item in stored_second["items"]] == device_ids[25:50]
    canonical_search = service.comparison(
        comparison_id=comparison_id, limit=25, offset=0, scope="device",
        result="all", q="000000000000017c",
    )
    assert canonical_search is not None
    assert canonical_search["filteredItemCount"] == 1
    assert canonical_search["items"][0]["subjectId"] == device_ids[-1]
    late_name_search = service.comparison(
        comparison_id=comparison_id, limit=25, offset=0, scope="all",
        result="all", q="Late Search Endpoint",
    )
    assert late_name_search is not None
    assert late_name_search["filteredItemCount"] == 1
    assert late_name_search["items"][0]["subjectId"] == relationship_id
    unknown = service.comparison(
        comparison_id=comparison_id, limit=25, offset=0, scope="device",
        result="unknown", q="Room", sort="result",
    )
    assert unknown is not None
    assert unknown["filteredItemCount"] == 1
    assert unknown["items"][0]["subjectId"] == device_ids[-1]

    expected_subject_ids = device_ids
    for limit in (25, 50, 100):
        pages = [
            service.comparison(
                comparison_id=comparison_id, limit=limit, offset=offset,
                scope="device", result="all", q="Room", sort="subject",
            )
            for offset in range(0, 125, limit)
        ]
        assert all(page is not None and page["filteredItemCount"] == 125 for page in pages)
        assert all(page["limit"] == limit for page in pages)
        rows = [item for page in pages for item in page["items"]]
        assert [item["subjectId"] for item in rows] == expected_subject_ids
        assert len({item["subjectId"] for item in rows}) == 125
        assert len(pages[-1]["items"]) == (125 % limit or limit)

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "DELETE FROM comparisons WHERE comparison_id=?", (comparison_id,)
        )
        connection.commit()
    derived_record = store.compare_endpoint_pair(
        network_id=before.network_id, dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=1, offset=0, scope="all", result="all",
    )
    assert derived_record is not None and derived_record[0] == "derived"
    derived_items = derived_record[1]["derived_items"]
    base_device_item = next(item for item in derived_items if item.scope == "device")
    base_relationship_item = next(
        item for item in derived_items if item.scope == "relationship"
    )
    derived_clones = []
    for index, device_id in enumerate(device_ids):
        comparable = index != 124
        compatibility = Compatibility(
            comparable, "changed" if comparable else "unknown", None,
            None if comparable else "endpoint-incomplete",
            () if comparable else ("endpoint-incomplete",),
        )
        derived_clones.append(replace(
            base_device_item, item_id=f"item:test-device-{index:02d}",
            subject_id=device_id, kind="categorical-transition", metric="role",
            unit=None, denominator_kind=None, before_value="router",
            after_value="leader", delta=None, direction=None,
            change=compatibility.change, sample_count=1,
            compatibility=compatibility,
        ))
    derived_clones.append(replace(
        base_relationship_item, item_id="item:test-late-relationship",
        subject_id=relationship_id, relationship_type="parent-child",
    ))
    original_derive_pair = service.store._derive_pair

    def derive_pair_with_extra_rows(connection, before_endpoint, after_endpoint):
        interval, items = original_derive_pair(
            connection, before_endpoint, after_endpoint,
        )
        return interval, [*items, *derived_clones]

    service.store._derive_pair = derive_pair_with_extra_rows
    assert len(service._resolve_comparison_device_labels(
        network_id=before.network_id, device_ids=device_ids,
    )) == 125
    derived_first = service.comparison_pair(
        network_id=before.network_id, dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=25, offset=0, scope="device", result="all", q="Room",
        sort="subject", direction="ascending",
    )
    derived_second = service.comparison_pair(
        network_id=before.network_id, dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=25, offset=25, scope="device", result="all", q="Room",
        sort="subject", direction="ascending",
    )
    assert derived_first is not None and derived_first["origin"] == "derived"
    assert derived_second is not None and derived_second["origin"] == "derived"
    assert derived_first["filteredItemCount"] == 125
    assert [item["subjectId"] for item in derived_first["items"]] == device_ids[:25]
    assert [item["subjectId"] for item in derived_second["items"]] == device_ids[25:50]
    for limit in (25, 50, 100):
        pages = [
            service.comparison_pair(
                network_id=before.network_id, dataset_id=before.dataset_id,
                before_assessment_id=before_assessment.assessment_id,
                after_assessment_id=after_assessment.assessment_id,
                limit=limit, offset=offset, scope="device", result="all",
                q="Room", sort="subject",
            )
            for offset in range(0, 125, limit)
        ]
        assert all(page is not None and page["filteredItemCount"] == 125 for page in pages)
        assert all(page["limit"] == limit for page in pages)
        rows = [item for page in pages for item in page["items"]]
        assert [item["subjectId"] for item in rows] == expected_subject_ids
        assert len({item["subjectId"] for item in rows}) == 125
        assert len(pages[-1]["items"]) == (125 % limit or limit)
    derived_late_search = service.comparison_pair(
        network_id=before.network_id, dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=25, offset=0, scope="all", result="all",
        q="Late Search Endpoint", sort="subject", direction="ascending",
    )
    assert derived_late_search is not None
    assert derived_late_search["filteredItemCount"] == 1
    assert derived_late_search["items"][0]["subjectId"] == relationship_id
    derived_unknown = service.comparison_pair(
        network_id=before.network_id, dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=25, offset=0, scope="device", result="unknown", q="Room",
        sort="result", direction="ascending",
    )
    assert derived_unknown is not None
    assert derived_unknown["filteredItemCount"] == 1
    assert derived_unknown["items"][0]["subjectId"] == device_ids[-1]


def test_legacy_comparison_without_relationship_type_column_stays_read_only(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    subject_id = "extaddr:8672766ae0578187"
    link = RelationshipSample(
        "link:legacy", "router-neighbor", subject_id, subject_id,
        None, None, None, None, None, None, None, None, ("snapshot.json",),
    )
    store.save_processing_result(replace(before, relationships=(link,)), before_assessment)
    store.save_processing_result(replace(after, relationships=(link,)), after_assessment)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("ALTER TABLE comparison_items DROP COLUMN relationship_type")
        connection.execute("DELETE FROM schema_migrations WHERE version>=9")
        connection.commit()
    before_read = (tmp_path / HOBAT_DATABASE_FILENAME).read_bytes()

    service = TDHealthReadService(tmp_path)
    comparison = service.comparison_pair(
        network_id=before.network_id,
        dataset_id=before.dataset_id,
        before_assessment_id=before_assessment.assessment_id,
        after_assessment_id=after_assessment.assessment_id,
        limit=25, offset=0,
    )
    assert comparison is not None
    assert all(
        item["relationshipType"] is None
        for item in comparison["items"]
        if item["itemKind"] == "relationship-change"
    )
    assert (tmp_path / HOBAT_DATABASE_FILENAME).read_bytes() == before_read


def test_comparison_relationship_type_rejects_corrupt_metadata_and_schema(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    subject_id = "extaddr:8672766ae0578187"
    link = RelationshipSample(
        "link:corrupt", "router-neighbor", subject_id, subject_id,
        None, None, None, None, None, None, None, None, ("snapshot.json",),
    )
    store.save_processing_result(replace(before, relationships=(link,)), before_assessment)
    store.save_processing_result(replace(after, relationships=(link,)), after_assessment)
    service = TDHealthReadService(tmp_path)
    query = {
        "network_id": before.network_id,
        "dataset_id": before.dataset_id,
        "before_assessment_id": before_assessment.assessment_id,
        "after_assessment_id": after_assessment.assessment_id,
        "limit": 25, "offset": 0,
    }
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "UPDATE comparison_items SET relationship_type='' "
            "WHERE item_kind='relationship-change'"
        )
    with pytest.raises(HealthCorruptStoreError, match="relationship type"):
        service.comparison_pair(**query)

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            "ALTER TABLE comparison_items DROP COLUMN relationship_type"
        )
    with pytest.raises(HealthCorruptStoreError, match="schema"):
        TDHealthReadService(tmp_path)


def test_endpoint_inventory_orders_equivalent_utc_instants_and_rejects_same_time_before(
    tmp_path,
) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    first, first_assessment = _result("1")
    first = replace(first, observed_at="2026-09-01T00:00:02+02:00")
    first_assessment = replace(first_assessment, assessed_at="2026-09-01T00:00:02+02:00")
    same_time, same_time_assessment = _result("2")
    same_time = replace(same_time, observed_at="2026-08-31T22:00:02Z")
    same_time_assessment = replace(
        same_time_assessment, assessed_at="2026-08-31T22:00:02Z"
    )
    later, later_assessment = _result("3")
    later = replace(later, observed_at="2026-09-01T00:00:03+02:00")
    later_assessment = replace(later_assessment, assessed_at="2026-09-01T00:00:03+02:00")
    store.save_processing_result(first, first_assessment)
    store.save_processing_result(same_time, same_time_assessment)
    store.save_processing_result(later, later_assessment)

    service = TDHealthReadService(tmp_path)
    page = service.comparison_endpoints(
        network_id=later.network_id, dataset_id=later.dataset_id,
        side="after", limit=25, offset=0,
    )
    assert [item["assessmentId"] for item in page["items"]] == [
        later_assessment.assessment_id,
        same_time_assessment.assessment_id,
        first_assessment.assessment_id,
    ]
    before_page = service.comparison_endpoints(
        network_id=later.network_id, dataset_id=later.dataset_id,
        side="before", after_assessment_id=same_time_assessment.assessment_id,
        limit=25, offset=0,
    )
    assert before_page["items"] == []
    assert before_page["total"] == 0


def test_shortcut_candidates_use_full_retained_history_and_include_partials(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    latest = None
    for day in range(1, 32):
        observation, assessment = _result(str(day))
        timestamp = f"2026-01-{day:02d}T00:00:00Z"
        observation = replace(
            observation, observed_at=timestamp, ingested_at=timestamp,
            completeness=Completeness.PARTIAL if day == 1 else Completeness.COMPLETE,
        )
        assessment = replace(assessment, assessed_at=timestamp)
        store.save_processing_result(observation, assessment)
        if day == 31:
            latest = assessment
    assert latest is not None

    page = TDHealthReadService(tmp_path).comparison_endpoints(
        network_id="extpan:78b9775b001c1cbe",
        dataset_id="otbr_cli_diagnostics_fetch", side="after",
        limit=25, offset=0, selected_assessment_id=latest.assessment_id,
    )
    assert page["selectedAfter"]["assessmentId"] == latest.assessment_id
    assert len(page["items"]) == 25
    assert "assessment-1" not in {item["assessmentId"] for item in page["items"]}
    shortcuts = {item["interval"]: item for item in page["shortcuts"]}
    assert shortcuts["1d"]["candidate"]["assessmentId"] == "assessment-30"
    assert shortcuts["1m"]["candidate"]["assessmentId"] == "assessment-1"
    assert shortcuts["1m"]["candidate"]["completeness"] == "partial"


def test_derived_reset_witness_matches_stored_header(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    before = replace(
        before,
        sources=(SourceEvidence(filename, "before", "final", "valid", before.observed_at),),
        metrics=(MetricSample(
            before.devices[0].device_id, "parentChanges", 9, "count", None, filename,
        ),),
    )
    after = replace(
        after,
        sources=(SourceEvidence(filename, "after", "final", "valid", after.observed_at),),
        metrics=(MetricSample(
            after.devices[0].device_id, "parentChanges", 2, "count", None, filename,
        ),),
    )
    store.save_processing_result(before, before_assessment)
    store.save_processing_result(after, after_assessment)
    service = TDHealthReadService(tmp_path)
    query = {
        "network_id": after.network_id,
        "dataset_id": after.dataset_id,
        "before_assessment_id": before_assessment.assessment_id,
        "after_assessment_id": after_assessment.assessment_id,
        "limit": 25,
        "offset": 0,
        "scope": "all",
        "result": "all",
    }
    stored = service.comparison_pair(**query)
    assert stored is not None
    assert stored["resetState"] == "reset-detected"
    assert stored["resetWitness"]
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM comparison_items")
        connection.execute("DELETE FROM comparisons")
        connection.commit()
    derived = service.comparison_pair(**query)
    assert derived is not None
    assert derived["resetState"] == stored["resetState"]
    assert derived["resetWitness"] == stored["resetWitness"]
    assert [
        (item["itemId"], item["resetState"], item["resetWitness"])
        for item in derived["items"]
    ] == [
        (item["itemId"], item["resetState"], item["resetWitness"])
        for item in stored["items"]
    ]


def test_derived_comparison_rejects_corrupt_source_timestamps(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    before, before_assessment = _result("1")
    after, after_assessment = _result("2")
    before = replace(
        before,
        sources=(SourceEvidence(filename, "before", "final", "valid", before.observed_at),),
    )
    after = replace(
        after,
        sources=(SourceEvidence(filename, "after", "final", "valid", after.observed_at),),
    )
    store.save_processing_result(before, before_assessment)
    store.save_processing_result(after, after_assessment)
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("DELETE FROM comparison_items")
        connection.execute("DELETE FROM comparisons")
        connection.execute(
            "UPDATE observation_sources SET source_observed_at='broken' "
            "WHERE observation_id=?", (before.observation_id,),
        )
        connection.commit()

    with pytest.raises(sqlite3.DatabaseError, match="Invalid stored health timestamp"):
        TDHealthReadService(tmp_path).comparison_pair(
            network_id=after.network_id, dataset_id=after.dataset_id,
            before_assessment_id=before_assessment.assessment_id,
            after_assessment_id=after_assessment.assessment_id,
            limit=25, offset=0,
        )


def test_pinned_roster_includes_observed_without_facts_and_designation_only(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    expected_id = "extaddr:0000000000000001"
    store.upsert_expected_device(observation.network_id, expected_id, "Alpha")
    store.save_processing_result(observation, assessment)
    service = TDHealthReadService(tmp_path)

    observed = service.roster(network_id=observation.network_id,
                              assessment_id=assessment.assessment_id)
    assert observed["schemaVersion"] == 2
    assert observed["total"] == 2 and observed["filteredTotal"] == 1
    assert observed["activeExpectedTotal"] == 1
    assert observed["devices"][0]["presenceState"] == "observed"
    assert observed["devices"][0]["rosterState"] == "untracked"

    page = service.roster(network_id=observation.network_id,
                          assessment_id=assessment.assessment_id, presence="all",
                          sort="label", limit=1)
    assert page["filteredTotal"] == 2
    assert page["devices"][0]["deviceId"] == expected_id
    assert page["devices"][0]["presenceState"] == "not-assessed"
    assert service.roster_device(network_id=observation.network_id,
                                 device_id=expected_id)["fields"]["deviceLabel"]["freshness"] == "absent"
    second = service.roster(network_id=observation.network_id,
                            assessment_id=assessment.assessment_id, presence="all",
                            sort="label", limit=1, offset=1)
    assert second["devices"][0]["deviceId"] == observation.devices[0].device_id
    assert service.roster(network_id=observation.network_id,
                          assessment_id=assessment.assessment_id, presence="not-assessed")["filteredTotal"] == 1

    try:
        service.roster(network_id="extpan:0000000000000000",
                       assessment_id=assessment.assessment_id)
    except ValueError:
        pass
    else:
        raise AssertionError("Cross-network assessment was accepted")


def test_pinned_roster_sorts_and_filters_complete_population_before_paging(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    for index in range(30):
        store.upsert_expected_device(observation.network_id, f"extaddr:{0x1000000000000000 + index:016x}",
                                     "Same" if index in (0, 29) else f"Room {index:02d}")
    store.save_processing_result(observation, assessment)
    service = TDHealthReadService(tmp_path)
    page = service.roster(network_id=observation.network_id,
                          assessment_id=assessment.assessment_id, presence="all", limit=25)
    assert page["total"] == page["filteredTotal"] == 31
    assert page["devices"][0]["displayLabel"] == "Room 01"
    second = service.roster(network_id=observation.network_id,
                            assessment_id=assessment.assessment_id, presence="all", limit=25, offset=25)
    assert second["devices"][3]["displayLabel"] == "Same · 00000000 (duplicate label)"
    assert second["devices"][4]["displayLabel"] == "Same · 0000001d (duplicate label)"
    filtered = service.roster(network_id=observation.network_id,
                              assessment_id=assessment.assessment_id, presence="not-assessed",
                              roster_state="expected", q="room", limit=5, offset=5)
    assert filtered["filteredTotal"] == 28
    assert filtered["devices"][0]["displayLabel"] == "Room 06"
    for sort in ("label", "presence", "rosterState", "lastObserved", "quality"):
        for direction in ("ascending", "descending"):
            ordered = service.roster(network_id=observation.network_id,
                                     assessment_id=assessment.assessment_id,
                                     presence="all", sort=sort, direction=direction, limit=100)
            assert len({device["deviceId"] for device in ordered["devices"]}) == 31
            if sort == "lastObserved":
                assert ordered["devices"][0]["deviceId"] == observation.devices[0].device_id
            if sort == "quality":
                assert ordered["devices"][0]["deviceId"] == "extaddr:1000000000000000"


def test_roster_page_sizes_cover_large_filtered_population_without_gaps(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    expected_ids = [
        f"extaddr:{0x2000000000000000 + index:016x}" for index in range(125)
    ]
    # Seed the same rows and lifecycle events before any assessments exist.
    seeded = [
        set_cli_roster_device(
            store, network_id=observation.network_id, device_id=device_id,
            label=f"Room {index:03d}", label_supplied=True, state=None,
        )
        for index, device_id in enumerate(expected_ids)
    ]
    assert [row.network_roster_revision for row in seeded] == list(range(1, 126))
    assert all(row.roster_state == "expected" and row.event_id for row in seeded)
    store.save_processing_result(observation, assessment)
    (tmp_path / "td-static-extaddr-device-label.json").write_text("[]", encoding="utf-8")
    service = TDHealthReadService(tmp_path)

    default_page = service.roster(
        network_id=observation.network_id, assessment_id=assessment.assessment_id,
        presence="all", roster_state="expected", q="Room",
    )
    assert default_page["limit"] == 100
    assert len(default_page["devices"]) == 100
    for limit in (25, 50, 100):
        pages = [
            service.roster(
                network_id=observation.network_id,
                assessment_id=assessment.assessment_id, presence="all",
                roster_state="expected", q="Room", sort="label", limit=limit,
                offset=offset,
            )
            for offset in range(0, 125, limit)
        ]
        assert all(page["filteredTotal"] == 125 for page in pages)
        assert all(page["limit"] == limit for page in pages)
        rows = [device for page in pages for device in page["devices"]]
        assert [device["displayLabel"] for device in rows] == [
            f"Room {index:03d}" for index in range(125)
        ]
        assert [device["deviceId"] for device in rows] == expected_ids
        assert len(pages[-1]["devices"]) == (125 % limit or limit)


def test_pinned_roster_projects_and_sorts_stored_table_facts(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    observation = replace(
        observation,
        observed_at=now.isoformat(),
        ingested_at=now.isoformat(),
        sources=(SourceEvidence(filename, "digest", "final", "valid", now.isoformat()),),
    )
    assessment = replace(assessment, assessed_at=now.isoformat())
    records = {
        "extaddr:0000000000000001": {
            "extAddress": "0000000000000001", "rloc16": "0x0010",
            "eui": "0011223344556677", "omrIpv6Address": "2001:db8::2",
            "isBorderRouter": False, "isRouter": True, "isLeader": False,
            "leaderData.partitionId": 10, "threadVersion": "Zeta",
            "threadStackVersion": "1.2", "vendorName": "zeta",
            "vendorModel": "Model-B", "vendorSwVersion": "v10",
        },
        "extaddr:0000000000000002": {
            "extAddress": "0000000000000002", "rloc16": "0x0002",
            "eui": "0011223344556677", "omrIpv6Address": "2001:db8::10",
            "isBorderRouter": False, "isRouter": False, "isLeader": True,
            "leaderData.partitionId": 2, "threadVersion": "Alpha",
            "threadStackVersion": "1.10", "vendorName": "Alpha",
            "vendorModel": "model-a", "vendorSwVersion": "v2",
        },
        "extaddr:0000000000000003": {
            "extAddress": "0000000000000003", "rloc16": "0x0001",
            "eui": "1011223344556677", "omrIpv6Address": "2001:db8::1",
            "isBorderRouter": True, "isRouter": False, "isLeader": False,
            "leaderData.partitionId": 0, "threadVersion": "bravo",
            "threadStackVersion": "1.1", "vendorName": "bravo",
            "vendorModel": "model-c", "vendorSwVersion": "v1",
        },
    }
    devices = tuple(
        DeviceSample(device_id, values["extAddress"], "router", None, False, (filename,))
        for device_id, values in records.items()
    )
    observation = replace(observation, devices=observation.devices + devices)
    facts = tuple(
        RosterFact(
            device_id, field, json.dumps(value), "transient", filename, 3, "high",
        )
        for device_id, values in records.items()
        for field, value in values.items()
    )
    store.save_processing_result(observation, assessment, roster_facts=facts)
    policy = load_health_manifest().roster_policy
    eui = json.dumps("0011223344556677")
    with closing(sqlite3.connect(store.path)) as connection, connection:
        for device_id in (
            "extaddr:0000000000000001", "extaddr:0000000000000002",
        ):
            connection.execute(
                """INSERT OR REPLACE INTO device_last_known
                   (network_id, device_id, field_key, value_json, value_class, source_file,
                    observation_id, source_observed_at, roster_policy_digest, source_rank,
                    confidence, conflict_state)
                   VALUES (?, ?, 'eui', ?, 'alias', ?, ?, ?, ?, 3, 'high', 'none')""",
                (observation.network_id, device_id, eui, filename,
                 observation.observation_id, now.isoformat(), policy.digest),
            )
        connection.execute(
            """INSERT OR REPLACE INTO device_last_known
               (network_id, device_id, field_key, value_json, value_class, source_file,
                observation_id, source_observed_at, roster_policy_digest, source_rank,
                confidence, conflict_state)
               VALUES (?, ?, 'eui', ?, 'alias', ?, ?, ?, ?, 3, 'high', 'none')""",
            (observation.network_id, "extaddr:0000000000000003",
             json.dumps("1011223344556677"), filename, observation.observation_id,
             now.isoformat(), policy.digest),
        )
        connection.execute(
            """INSERT INTO device_identity_conflicts
               (network_id, device_id, field_key, value_json, other_device_id,
                observation_id, source_observed_at, roster_policy_digest, confidence)
               VALUES (?, ?, 'eui', ?, ?, ?, ?, ?, 'high')""",
            (observation.network_id, "extaddr:0000000000000001", eui,
             "extaddr:0000000000000002", observation.observation_id,
             now.isoformat(), policy.digest),
        )
    service = TDHealthReadService(tmp_path)
    base = {
        "network_id": observation.network_id,
        "assessment_id": assessment.assessment_id,
        "presence": "all",
        "limit": 2,
        "read_time": now,
    }
    all_rows = {**base, "limit": 100}

    page = service.roster(**all_rows)
    row = next(device for device in page["devices"]
               if device["deviceId"] == "extaddr:0000000000000001")
    assert tuple(row["fields"]) == ROSTER_TABLE_FIELDS
    assert row["fields"]["leaderData.partitionId"]["value"] == 10
    assert row["fields"]["isBorderRouter"]["value"] is False
    detail = service.roster_device(
        network_id=observation.network_id,
        assessment_id=assessment.assessment_id,
        device_id=row["deviceId"],
        read_time=now,
    )
    assert detail is not None
    assert all(row["fields"][field] == detail["fields"][field]
               for field in ROSTER_TABLE_FIELDS)
    assert detail["fields"]["eui"]["conflictState"] == "alias-collision"
    assert detail["fields"]["eui"]["otherDeviceId"] == "extaddr:0000000000000002"
    absent = next(device for device in page["devices"]
                  if device["deviceId"] == observation.devices[0].device_id)
    assert absent["fields"]["eui"] == {
        "value": None, "freshness": "absent", "conflictState": "none",
    }
    assert absent["fields"]["extAddress"]["value"] is None
    zero_partition = next(
        device for device in page["devices"]
        if device["deviceId"] == "extaddr:0000000000000003"
    )
    assert zero_partition["fields"]["leaderData.partitionId"]["value"] == 0

    expected_partition = [
        "extaddr:0000000000000003", "extaddr:0000000000000002",
        "extaddr:0000000000000001",
    ]
    for direction, ordered in (
        ("ascending", expected_partition),
        ("descending", list(reversed(expected_partition))),
    ):
        pages = [
            service.roster(**base, sort="leaderData.partitionId",
                           direction=direction, offset=offset)
            for offset in (0, 2)
        ]
        actual = [device["deviceId"] for result in pages for device in result["devices"]]
        assert actual == ordered + [observation.devices[0].device_id]

    ids = {
        "one": "extaddr:0000000000000001",
        "two": "extaddr:0000000000000002",
        "three": "extaddr:0000000000000003",
        "absent": observation.devices[0].device_id,
    }
    expected_orders = {
        "extAddress": (("one", "two", "three"), ("three", "two", "one")),
        "rloc16": (("three", "two", "one"), ("one", "two", "three")),
        "eui": (("one", "two", "three"), ("three", "one", "two")),
        "omrIpv6Address": (("three", "one", "two"), ("two", "one", "three")),
        "isBorderRouter": (("one", "two", "three"), ("three", "one", "two")),
        "isRouter": (("two", "three", "one"), ("one", "two", "three")),
        "isLeader": (("one", "three", "two"), ("two", "one", "three")),
        "leaderData.partitionId": (("three", "two", "one"), ("one", "two", "three")),
        "threadVersion": (("two", "three", "one"), ("one", "three", "two")),
        "threadStackVersion": (("three", "two", "one"), ("one", "two", "three")),
        "vendorName": (("two", "three", "one"), ("one", "three", "two")),
        "vendorModel": (("two", "one", "three"), ("three", "one", "two")),
        "vendorSwVersion": (("three", "one", "two"), ("two", "one", "three")),
    }
    assert tuple(expected_orders) == ROSTER_TABLE_FIELDS
    for field, (ascending, descending) in expected_orders.items():
        for direction, expected in (
            ("ascending", ascending), ("descending", descending),
        ):
            ordered = service.roster(**all_rows, sort=field, direction=direction)
            actual = [device["deviceId"] for device in ordered["devices"]]
            assert actual == [
                *(ids[name] for name in expected), ids["absent"],
            ], f"Unexpected {direction} ordering for {field}"

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            """UPDATE device_last_known SET roster_policy_digest=NULL
               WHERE device_id=? AND field_key='vendorName'""",
            ("extaddr:0000000000000002",),
        )
        connection.execute(
            """UPDATE device_last_known SET conflict_state='cross-source'
               WHERE device_id=? AND field_key='threadVersion'""",
            ("extaddr:0000000000000003",),
        )
    unknown_page = service.roster(**all_rows, sort="label")
    unknown = next(device for device in unknown_page["devices"]
                   if device["deviceId"] == ids["two"])
    assert unknown["fields"]["vendorName"]["value"] == "Alpha"
    assert unknown["fields"]["vendorName"]["freshness"] == "unknown"
    conflicted = next(device for device in unknown_page["devices"]
                      if device["deviceId"] == ids["three"])
    assert conflicted["fields"]["threadVersion"]["value"] == "bravo"
    assert conflicted["fields"]["threadVersion"]["conflictState"] == "cross-source"

    expiring_field = next(
        field for field in ROSTER_TABLE_FIELDS
        if policy.freshness_seconds[field] is not None
    )
    expiry = policy.freshness_seconds[expiring_field]
    stale_page = service.roster(
        **{**all_rows, "read_time": now + timedelta(seconds=expiry + 1)},
        sort="label",
    )
    stale = next(device for device in stale_page["devices"]
                 if device["deviceId"] == ids["one"])
    assert stale["fields"][expiring_field]["value"] == records[ids["one"]][expiring_field]
    assert stale["fields"][expiring_field]["freshness"] == "stale"

    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute(
            """UPDATE device_last_known SET value_json='"not-an-ipv6-address"'
               WHERE device_id=? AND field_key='omrIpv6Address'""",
            ("extaddr:0000000000000001",),
        )
    with pytest.raises(HealthCorruptStoreError, match="Invalid stored roster IPv6 address"):
        service.roster(**base, sort="omrIpv6Address")


def test_intermittent_roster_actions_do_not_offer_mark_offline(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, assessment = _result()
    device_id = observation.devices[0].device_id
    store.upsert_expected_device(
        observation.network_id, device_id, "Occasional", "intermittent",
    )
    store.save_processing_result(observation, assessment)

    detail = TDHealthReadService(tmp_path).roster_device(
        network_id=observation.network_id, device_id=device_id,
        assessment_id=assessment.assessment_id,
    )

    assert detail["rosterState"] == "intermittent"
    assert detail["allowedActions"] == ["retire"]
    assert detail["disabledActionReasons"]["mark-offline"] == "invalid-transition"


def test_finding_groups_follow_operator_presentation_order() -> None:
    findings = [
        {
            "ruleId": rule_id,
            "status": "moderate",
            "scope": "device",
            "rank": 1,
            "title": rule_id,
            "summary": "summary",
            "confidence": "high",
            "deviceIds": [],
            "relationshipIds": [],
            "endpoints": [],
        }
        for rule_id in (
            "device.attachment-failure",
            "device.parentChanges",
            "device.other",
            "device.totalMacErrorRatio",
            "relationship.queued-messages",
            "relationship.directional-quality",
            "relationship.bidirectional-lq3",
            "network.observed-link-quality-ratios",
            "observation.duplicate-source-entry",
            "device.diagnostic-timeout",
            "device.multiple-reporters-high-error",
            "device.offline",
            "device.missing",
            "device.observed",
            "network.current-path-redundancy",
            "network.router-redundancy",
            "network.border-router-redundancy",
        )
    ]

    groups = TDHealthReadService._group_findings(findings)

    assert [group["ruleId"] for group in groups] == [
        "network.border-router-redundancy",
        "network.router-redundancy",
        "network.current-path-redundancy",
        "network.observed-link-quality-ratios",
        "observation.duplicate-source-entry",
        "device.observed",
        "device.missing",
        "device.offline",
        "device.diagnostic-timeout",
        "device.multiple-reporters-high-error",
        "device.parentChanges",
        "device.totalMacErrorRatio",
        "device.attachment-failure",
        "device.other",
        "relationship.bidirectional-lq3",
        "relationship.directional-quality",
        "relationship.queued-messages",
    ]
    assert [group["title"] for group in groups[:5]] == [
        "Border Router Redundancy",
        "Router Redundancy",
        "Router Path Redundancy",
        "Network Link Quality Distribution",
        "Duplicate Relationships in Source Data",
    ]


def test_directional_quality_variants_form_distinct_groups() -> None:
    base = {
        "ruleId": "relationship.directional-quality",
        "status": "moderate",
        "scope": "relationship",
        "rank": 20,
        "title": "Link Quality or Delivery Degradation",
        "summary": "summary",
        "confidence": "high",
        "deviceIds": [],
        "relationshipIds": [],
        "endpoints": [],
    }

    groups = TDHealthReadService._group_findings(
        [
            {**base, "presentationVariant": None},
            {**base, "presentationVariant": "delivery-errors-adequate-signal"},
        ]
    )

    assert len(groups) == 2
    assert {group["title"] for group in groups} == {
        "Link Quality or Delivery Degradation",
        "High Delivery Errors Despite Acceptable Signal",
    }


def test_legacy_assessment_projects_catalog_metadata_and_unknown_fallback(tmp_path) -> None:
    database_path = tmp_path / HOBAT_DATABASE_FILENAME
    store = SQLiteHealthStore(database_path)
    store.save_processing_result(*_result())
    with closing(sqlite3.connect(database_path)) as connection, connection:
        connection.execute(
            "UPDATE assessments SET evaluator_version='legacy-unknown', profile_id='legacy-unknown'"
        )
        connection.executemany(
            "INSERT INTO findings VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                (
                    "assessment-1", "known-legacy", "relationship.directional-quality",
                    "moderate", "relationship", 20,
                    "High Delivery Errors Despite Acceptable Signal", "Legacy summary",
                    "Legacy description", '{"evidenceKind":"current"}', "medium",
                    "Legacy action", "Legacy verify", "[]", "[]", "[]",
                ),
                (
                    "assessment-1", "unknown-legacy", "legacy.rule", "unknown",
                    "device", 10, "Legacy title", "Legacy summary", "Legacy description",
                    "{}", "low", "Legacy action", "Legacy verify", "[]", "[]", "[]",
                ),
            ),
        )

    result = TDHealthReadService(tmp_path).assessment(
        assessment_id="assessment-1", grouped=False
    )

    assert result is not None
    assert result["evaluatorVersion"] == "legacy-unknown"
    findings = {finding["findingId"]: finding for finding in result["findings"]}
    known = findings["known-legacy"]
    assert known["presentationVariant"] == "delivery-errors-adequate-signal"
    assert known["title"] == "High Delivery Errors Despite Acceptable Signal"
    assert known["evidenceKind"] == known["evidence"]["evidenceKind"] == "snapshot"
    assert known["materiality"] == known["evidence"]["materiality"] == "relationship"
    assert known["actionKey"] == "health.relationship.directional-quality.action"
    assert known["verificationKey"] == "health.relationship.directional-quality.verify"
    assert known["whyItMatters"] != "Legacy description"

    unknown = findings["unknown-legacy"]
    assert unknown["title"] == "Legacy title"
    assert unknown["whyItMatters"] == "Legacy description"
    assert unknown["evidenceKind"] == "historical"
    assert unknown["materiality"] == "informational"
    assert unknown["actionKey"] == "health.legacy.rule.action"
    assert unknown["verificationKey"] == "health.legacy.rule.verify"


def test_observation_page_is_bounded(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    for suffix in ("1", "2", "3"):
        store.save_processing_result(*_result(suffix))

    page = TDHealthReadService(tmp_path).observations(
        network_id=None, limit=2, offset=1
    )
    assert page["limit"] == 2
    assert page["offset"] == 1
    assert len(page["items"]) == 2


def test_read_service_does_not_modify_or_initialize_store(tmp_path) -> None:
    database_path = tmp_path / HOBAT_DATABASE_FILENAME
    SQLiteHealthStore(database_path).save_processing_result(*_result())
    before = (database_path.read_bytes(), os.stat(database_path).st_mtime_ns)

    TDHealthReadService(tmp_path).capabilities()

    assert (database_path.read_bytes(), os.stat(database_path).st_mtime_ns) == before


def test_assessment_findings_are_filtered_and_bounded(tmp_path) -> None:
    SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME).save_processing_result(*_result())

    result = TDHealthReadService(tmp_path).assessment(
        assessment_id="assessment-1",
        grouped=False,
        scope="device",
        limit=1,
        offset=0,
    )

    assert result is not None
    assert len(result["findings"]) <= 1
    assert all(finding["scope"] == "device" for finding in result["findings"])