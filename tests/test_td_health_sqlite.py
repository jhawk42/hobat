"""Storing checks, facts and the roster, and purging them."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from td_health_checks import CheckFacts
from td_health_observation_model import (
    Completeness, DeviceSample, Observation, RelationshipSample, SourceEvidence,
)
from td_health_observation_store import HealthStoreFutureSchemaError
from td_health_roster import RosterFact
from td_health_roster_mutation import apply_browser_roster_action, set_cli_roster_device
from td_health_schema import SCHEMA_VERSION
from td_health_sqlite import SQLiteHealthStore

NETWORK = "extpan:78b9775b001c1cbe"
DEVICE = "extaddr:8672766ae0578187"
CLI = "td-otbr-cli-networkdiag-fetch-all.json"
COMPLETE = CheckFacts((("otbr-cli", "complete"),), ())


def expect_device(store, network_id, device_id, label=None, state=None):
    set_cli_roster_device(
        store, network_id=network_id, device_id=device_id, label=label, state=state,
        label_supplied=label is not None,
    )


def _result(suffix: str = "1", *, day: int = 1) -> tuple[Observation, CheckFacts]:
    """One complete check that saw one device."""
    time = f"2026-09-{day:02d}T00:00:0{suffix[-1]}+00:00"
    return Observation(
        observation_id=f"observation-{suffix}", datasource_id="multi-source",
        dataset_id="multi_source_unified", network_id=NETWORK, network_name="island",
        observed_at=time, ingested_at=time, completeness=Completeness.COMPLETE,
        source_set_digest=f"digest-{suffix}",
        sources=(SourceEvidence(CLI, f"cli-{suffix}", "final", "valid", time),),
        devices=(DeviceSample(DEVICE, DEVICE.removeprefix("extaddr:"), "router", None, False, (CLI,)),),
        relationships=(),
    ), COMPLETE


def _database_dump(store: SQLiteHealthStore) -> tuple[str, ...]:
    with closing(sqlite3.connect(store.path)) as connection:
        return tuple(connection.iterdump())


def test_save_is_atomic_and_stores_the_same_check_once(tmp_path, monkeypatch) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    empty = _database_dump(store)

    def fail(*_args):
        raise RuntimeError("injected failure")

    with monkeypatch.context() as patch:
        patch.setattr("td_health_sqlite.insert_check_facts", fail)
        with pytest.raises(RuntimeError, match="injected"):
            store.save_check(*_result())
    assert _database_dump(store) == empty
    assert [store.save_check(*_result()), store.save_check(*_result())] == [True, False]
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 1


def test_locked_database_closes_failed_connection_and_allows_retry(tmp_path, monkeypatch) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    connect = sqlite3.connect
    connections = []

    def track(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        return connection

    with closing(connect(store.path)) as blocker:
        blocker.execute("PRAGMA journal_mode=DELETE")
        blocker.execute("BEGIN EXCLUSIVE")
        try:
            with monkeypatch.context() as patch:
                patch.setattr(sqlite3, "connect", track)
                try:
                    with pytest.raises(sqlite3.OperationalError, match="database is locked"):
                        store.purge_all()
                    assert len(connections) == 1
                    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
                        connections[0].execute("SELECT 1")
                finally:
                    for connection in connections:
                        connection.close()
        finally:
            blocker.rollback()

    assert store.save_check(*_result())


def test_newer_schema_is_rejected(tmp_path) -> None:
    path = tmp_path / "health.db"
    SQLiteHealthStore(path)
    with closing(sqlite3.connect(path)) as connection, connection:
        connection.execute("INSERT INTO schema_migrations VALUES (?, 'later')", (SCHEMA_VERSION + 1,))
    for read_only in (False, True):
        with pytest.raises(HealthStoreFutureSchemaError):
            SQLiteHealthStore(path, read_only=read_only)


def test_last_known_facts_follow_source_time_and_complete_sources(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")

    def save(suffix: str, value: str, time: str, state: str = "complete") -> str:
        observation, _ = _result(suffix)
        observation = replace(observation, sources=(SourceEvidence(CLI, suffix, "final", "valid", time),))
        store.save_check(
            observation, CheckFacts((("otbr-cli", state),), ()),
            roster_facts=(RosterFact(DEVICE, "role", json.dumps(value), "transient", CLI, 3, "high"),),
        )
        return observation.observation_id

    def role():
        with closing(sqlite3.connect(store.path)) as connection:
            return connection.execute(
                "SELECT value_json, observation_id FROM device_last_known WHERE field_key='role'").fetchone()

    first = save("1", "router", "2026-09-01T00:00:00+00:00")
    save("2", "child", "2026-09-01T00:00:00+00:00")
    save("3", "leader", "2026-09-02T00:00:00+00:00", "partial")
    assert role() == ('"router"', first)
    newest = save("4", "leader", "2026-09-02T00:00:00+00:00")
    assert role() == ('"leader"', newest)


def test_observation_retention_is_bounded(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db", max_observations=2)
    for suffix in ("1", "2", "3"):
        store.save_check(*_result(suffix))

    with closing(sqlite3.connect(store.path)) as connection, connection:
        rows = connection.execute(
            "SELECT observation_id FROM observations ORDER BY observed_at"
        ).fetchall()
    assert rows == [("observation-2",), ("observation-3",)]


def test_observation_retention_prunes_orphaned_identities(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db", max_observations=1)
    expired_observation, facts = _result("1")
    expired_device = expired_observation.devices[0]
    orphaned_device = DeviceSample(
        "extaddr:8899aabbccddeeff",
        "8899aabbccddeeff",
        "child",
        None,
        False,
        ("snapshot.json",),
    )
    expired_observation = replace(
        expired_observation,
        devices=(expired_device, orphaned_device),
    )
    retained_device = DeviceSample(
        "extaddr:0011223344556677",
        "0011223344556677",
        "child",
        None,
        False,
        ("snapshot.json",),
    )
    retained_observation, _ = _result("2")
    retained_observation = replace(
        retained_observation,
        devices=(retained_device,),
        relationships=(
            RelationshipSample(
                "relationship-retained",
                "neighbor",
                retained_device.device_id,
                expired_device.device_id,
                3,
                3,
                None,
                None,
                None,
                None,
                None,
                retained_device.device_id,
                ("snapshot.json",),
            ),
        ),
    )

    expect_device(
        store, expired_observation.network_id, expired_device.device_id, "Retained roster"
    )
    store.save_check(expired_observation, facts)
    store.save_check(retained_observation, facts)

    with closing(sqlite3.connect(store.path)) as connection, connection:
        device_ids = {
            row[0] for row in connection.execute("SELECT device_id FROM devices")
        }
        assert device_ids == {expired_device.device_id, retained_device.device_id}
        assert orphaned_device.device_id not in device_ids
        assert connection.execute(
            "SELECT relationship_id FROM relationships"
        ).fetchall() == [("relationship-retained",)]


def test_age_purge_is_exclusive_and_always_keeps_the_newest_checks(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    expect_device(store, NETWORK, DEVICE, "Router")
    # Night 5 and 6 are incomplete, so nights 3 and 4 are the newest complete ones.
    for day in range(1, 7):
        observation, facts = _result(str(day), day=day)
        store.save_check(observation, facts if day < 5 else CheckFacts((("otbr-cli", "partial"),), ()))

    def stored():
        with closing(sqlite3.connect(store.path)) as connection:
            return [row[0][-1] for row in connection.execute(
                "SELECT observation_id FROM observations ORDER BY observed_at")]

    # Exactly at the cutoff is kept.
    cutoff = datetime(2026, 9, 2, 0, 0, 2, tzinfo=timezone.utc)
    assert store.purge_before(cutoff, dry_run=True).deleted["observations"] == 1
    assert stored() == list("123456")
    assert store.purge_before(cutoff.astimezone(timezone(timedelta(hours=-8)))).deleted["observations"] == 1
    assert stored() == list("23456")
    result = store.purge_before(datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert result.deleted["observations"] == 1 and result.deleted["expected_devices"] == 0
    assert stored() == list("3456")


def test_age_purge_rejects_naive_cutoff_without_deletions(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    for suffix in ("1", "2"):
        store.save_check(*_result(suffix))
    baseline = _database_dump(store)
    with pytest.raises(ValueError, match="Purge cutoff must include a timezone"):
        store.purge_before(datetime(2026, 9, 1, 0, 0, 2))
    assert _database_dump(store) == baseline


def test_purge_all_removes_health_records_but_preserves_other_tables(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    expect_device(
        store, "extpan:78b9775b001c1cbe", "extaddr:8672766ae0578187", "Router"
    )
    store.save_check(*_result())
    with closing(sqlite3.connect(store.path)) as connection, connection:
        connection.execute("CREATE TABLE other_hobat_data(value TEXT)")
        connection.execute("INSERT INTO other_hobat_data VALUES ('keep')")

    preview = store.purge_all(dry_run=True)
    assert preview.deleted["observations"] == 1
    assert store.store_capabilities()["observationCount"] == 1

    result = store.purge_all()
    assert result.deleted["observations"] == 1
    assert result.deleted["expected_devices"] == 1
    assert result.deleted["roster_lifecycle_events"] == 1
    assert result.deleted["network_roster_revisions"] == 1
    with closing(sqlite3.connect(store.path)) as connection, connection:
        assert connection.execute("SELECT value FROM other_hobat_data").fetchone() == ("keep",)
        assert connection.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] > 0
    repeated = store.purge_all()
    assert all(count == 0 for count in repeated.deleted.values())


def test_purge_device_removes_only_that_device_from_its_network(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    other_network, neighbor = "extpan:0011223344556677", "extaddr:0011223344556677"
    observation, facts = _result()
    both = (*observation.devices, DeviceSample(neighbor, neighbor[8:], "child", None, False, (CLI,)))
    observation = replace(observation, devices=both, relationships=(RelationshipSample(
        "link", "parent-child", DEVICE, neighbor, 3, 3, None, None, None, None, None, DEVICE, (CLI,),
    ),))
    store.save_check(observation, facts)
    store.save_check(replace(_result("2")[0], network_id=other_network), facts)
    for device in (DEVICE, neighbor):
        expect_device(store, NETWORK, device, "Label", "expected")

    with pytest.raises(ValueError, match="multiple networks"):
        store.purge_device(DEVICE)
    before = _database_dump(store)
    preview = store.purge_device(DEVICE, network_id=NETWORK, dry_run=True)
    assert _database_dump(store) == before
    result = store.purge_device(DEVICE, network_id=NETWORK)
    assert result.deleted == preview.deleted
    assert {table: count for table, count in result.deleted.items() if count > 0} == {
        "device_samples": 1, "relationship_samples": 1, "relationships": 1, "expected_devices": 1,
        "roster_lifecycle_events": 1,
    }
    assert [row["device_id"] for row in store.expected_device_records(NETWORK)] == [neighbor]
    with closing(sqlite3.connect(store.path)) as connection:
        assert connection.execute("SELECT observation_id, device_id FROM device_samples ORDER BY 1").fetchall() == [
            ("observation-1", neighbor), ("observation-2", DEVICE)]
        assert connection.execute("SELECT revision FROM network_roster_revisions").fetchall() == [(3,)]


def test_device_purge_removes_noop_receipts_for_the_scoped_device(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    network_id = "extpan:78b9775b001c1cbe"
    device_id = "extaddr:8672766ae0578187"
    expect_device(store, network_id, device_id, "Router")
    action = {
        "network_id": network_id, "device_id": device_id,
        "action": "mark-offline", "expected_revision": 1,
        "context_check_id": None, "device_label": None, "reason": None,
    }
    apply_browser_roster_action(
        store, **action, request_id="63b4c344-c7f9-41ce-9f3e-a62d4eb7b116",
    )
    action["expected_revision"] = 2
    result, changed = apply_browser_roster_action(
        store, **action, request_id="73b4c344-c7f9-41ce-9f3e-a62d4eb7b116",
    )
    assert not changed
    assert result["eventId"] is None

    store.purge_device(device_id, network_id=network_id)

    with closing(sqlite3.connect(store.path)) as connection, connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM roster_mutation_receipts WHERE device_id=?",
            (device_id,),
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT revision FROM network_roster_revisions WHERE network_id=?",
            (network_id,),
        ).fetchone() == (3,)


def test_purge_rolls_back_completely_on_failure(tmp_path, monkeypatch) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    store.save_check(*_result())

    def fail(_connection):
        raise RuntimeError("injected purge failure")

    monkeypatch.setattr(store, "_delete_orphans", fail)
    with pytest.raises(RuntimeError, match="injected purge failure"):
        store.purge_all()
    assert store.store_capabilities()["observationCount"] == 1


def test_roster_cli_writes_are_audited_revisioned_and_label_only_is_nonreactivating(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / "health.db")
    network_id = "extpan:78b9775b001c1cbe"
    device_id = "extaddr:8672766ae0578187"

    expect_device(store, network_id, device_id, "Desk", "intentionally-offline")
    expect_device(store, network_id, device_id, "Office")
    row = store.expected_device_records(network_id)[0]
    assert row["roster_state"] == "intentionally-offline"
    assert row["label"] == "Office"
    assert row["expected_since"] is None
    assert row["revision"] == 2

    expect_device(store, network_id, device_id, None)
    assert store.expected_device_records(network_id)[0]["revision"] == 2
    expect_device(store, network_id, device_id, None, "expected")
    reactivated = store.expected_device_records(network_id)[0]
    assert reactivated["roster_state"] == "expected"
    assert reactivated["expected_since"] is not None
    assert reactivated["revision"] == 3

    with closing(sqlite3.connect(store.path)) as connection, connection:
        assert connection.execute(
            "SELECT revision FROM network_roster_revisions WHERE network_id=?",
            (network_id,),
        ).fetchone() == (3,)
        events = connection.execute(
            """SELECT action, from_state, to_state, previous_label, new_label,
                      device_revision, network_revision
               FROM roster_lifecycle_events ORDER BY network_revision"""
        ).fetchall()
        assert events == [
            ("enroll", None, "intentionally-offline", None, "Desk", 1, 1),
            ("set-label", "intentionally-offline", "intentionally-offline", "Desk", "Office", 2, 2),
            ("set-state", "intentionally-offline", "expected", "Office", "Office", 3, 3),
        ]
