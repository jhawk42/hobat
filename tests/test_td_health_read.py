"""Read-only roster pages and details."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from td_health_manifest import load_health_manifest
from td_health_observation_model import DeviceSample, SourceEvidence
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_read import (
    ROSTER_TABLE_FIELDS, HealthCorruptStoreError, HealthEndpointUnavailableError, TDHealthReadService,
)
from td_health_roster import RosterFact
from td_health_roster_mutation import set_cli_roster_device
from td_health_sqlite import SQLiteHealthStore
from test_td_health_sqlite import _result, expect_device


def test_pinned_roster_includes_observed_without_facts_and_designation_only(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, facts = _result()
    expected_id = "extaddr:0000000000000001"
    expect_device(store, observation.network_id, expected_id, "Alpha")
    store.save_check(observation, facts)
    service = TDHealthReadService(tmp_path)

    observed = service.roster(network_id=observation.network_id,
                              check_id=observation.observation_id)
    assert observed["schemaVersion"] == 2
    assert observed["total"] == 2 and observed["filteredTotal"] == 1
    assert observed["activeExpectedTotal"] == 1
    assert observed["devices"][0]["presenceState"] == "observed"
    assert observed["devices"][0]["rosterState"] == "untracked"

    page = service.roster(network_id=observation.network_id,
                          check_id=observation.observation_id, presence="all",
                          sort="label", limit=1)
    assert page["filteredTotal"] == 2
    assert page["devices"][0]["deviceId"] == expected_id
    assert page["devices"][0]["presenceState"] == "not-assessed"
    assert service.roster_device(network_id=observation.network_id,
                                 device_id=expected_id)["fields"]["deviceLabel"]["freshness"] == "absent"
    second = service.roster(network_id=observation.network_id,
                            check_id=observation.observation_id, presence="all",
                            sort="label", limit=1, offset=1)
    assert second["devices"][0]["deviceId"] == observation.devices[0].device_id
    assert service.roster(network_id=observation.network_id,
                          check_id=observation.observation_id, presence="not-assessed")["filteredTotal"] == 1

    with pytest.raises(HealthEndpointUnavailableError):
        service.roster(network_id="extpan:0000000000000001", check_id=observation.observation_id)


def test_pinned_roster_sorts_and_filters_complete_population_before_paging(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, facts = _result()
    for index in range(30):
        expect_device(store, observation.network_id, f"extaddr:{0x1000000000000000 + index:016x}",
                                     "Same" if index in (0, 29) else f"Room {index:02d}")
    store.save_check(observation, facts)
    service = TDHealthReadService(tmp_path)
    page = service.roster(network_id=observation.network_id,
                          check_id=observation.observation_id, presence="all", limit=25)
    assert page["total"] == page["filteredTotal"] == 31
    assert page["devices"][0]["displayLabel"] == "Room 01"
    second = service.roster(network_id=observation.network_id,
                            check_id=observation.observation_id, presence="all", limit=25, offset=25)
    assert second["devices"][3]["displayLabel"] == "Same · 00000000 (duplicate label)"
    assert second["devices"][4]["displayLabel"] == "Same · 0000001d (duplicate label)"
    filtered = service.roster(network_id=observation.network_id,
                              check_id=observation.observation_id, presence="not-assessed",
                              roster_state="expected", q="room", limit=5, offset=5)
    assert filtered["filteredTotal"] == 28
    assert filtered["devices"][0]["displayLabel"] == "Room 06"
    for sort in ("label", "presence", "rosterState", "lastObserved", "quality"):
        for direction in ("ascending", "descending"):
            ordered = service.roster(network_id=observation.network_id,
                                     check_id=observation.observation_id,
                                     presence="all", sort=sort, direction=direction, limit=100)
            assert len({device["deviceId"] for device in ordered["devices"]}) == 31
            if sort == "lastObserved":
                assert ordered["devices"][0]["deviceId"] == observation.devices[0].device_id
            if sort == "quality":
                assert ordered["devices"][0]["deviceId"] == "extaddr:1000000000000000"


def test_roster_page_sizes_cover_large_filtered_population_without_gaps(tmp_path) -> None:
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    observation, facts = _result()
    expected_ids = [
        f"extaddr:{0x2000000000000000 + index:016x}" for index in range(125)
    ]
    # Seed the same rows and lifecycle events before any check exists.
    seeded = [
        set_cli_roster_device(
            store, network_id=observation.network_id, device_id=device_id,
            label=f"Room {index:03d}", label_supplied=True, state=None,
        )
        for index, device_id in enumerate(expected_ids)
    ]
    assert [row.network_roster_revision for row in seeded] == list(range(1, 126))
    assert all(row.roster_state == "expected" and row.event_id for row in seeded)
    store.save_check(observation, facts)
    (tmp_path / "td-static-extaddr-device-label.json").write_text("[]", encoding="utf-8")
    service = TDHealthReadService(tmp_path)

    default_page = service.roster(
        network_id=observation.network_id, check_id=observation.observation_id,
        presence="all", roster_state="expected", q="Room",
    )
    assert default_page["limit"] == 100
    assert len(default_page["devices"]) == 100
    for limit in (25, 50, 100):
        pages = [
            service.roster(
                network_id=observation.network_id,
                check_id=observation.observation_id, presence="all",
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
    observation, facts = _result()
    now = datetime.now(timezone.utc).replace(microsecond=0)
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    observation = replace(
        observation,
        observed_at=now.isoformat(),
        ingested_at=now.isoformat(),
        sources=(SourceEvidence(filename, "digest", "final", "valid", now.isoformat()),),
    )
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
    roster_facts = tuple(
        RosterFact(
            device_id, field, json.dumps(value), "transient", filename, 3, "high",
        )
        for device_id, values in records.items()
        for field, value in values.items()
    )
    store.save_check(observation, facts, roster_facts=roster_facts)
    service = TDHealthReadService(tmp_path)
    base = {
        "network_id": observation.network_id,
        "check_id": observation.observation_id,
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
        check_id=observation.observation_id,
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

    policy = load_health_manifest().roster_policy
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
    observation, facts = _result()
    device_id = observation.devices[0].device_id
    expect_device(
        store, observation.network_id, device_id, "Occasional", "intermittent",
    )
    store.save_check(observation, facts)

    detail = TDHealthReadService(tmp_path).roster_device(
        network_id=observation.network_id, device_id=device_id,
        check_id=observation.observation_id,
    )

    assert detail["rosterState"] == "intermittent"
    assert detail["allowedActions"] == ["retire"]
    assert detail["disabledActionReasons"]["mark-offline"] == "invalid-transition"


def test_read_service_does_not_modify_or_initialize_store(tmp_path) -> None:
    database_path = tmp_path / HOBAT_DATABASE_FILENAME
    SQLiteHealthStore(database_path).save_check(*_result())
    before = (database_path.read_bytes(), os.stat(database_path).st_mtime_ns)

    TDHealthReadService(tmp_path).capabilities()

    assert (database_path.read_bytes(), os.stat(database_path).st_mtime_ns) == before
