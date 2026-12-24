"""Turning Unified evidence into one stored check."""

import json
import os
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from td_health_manifest import load_health_manifest
from td_health_processor import HealthProcessingError, build_check, process_check
from td_health_roster_mutation import set_cli_roster_device
from td_health_sqlite import SQLiteHealthStore
from td_unified_dataset import build_unified_dataset, read_original_evidence
from test_td_unified_dataset import (
    NETWORK, SOURCE_TIME, _entry, _save, _seed, _seed_ha, _seed_ha_transport_members,
)


IDS = ("otbr_cli_unified", "otbr_restapi_unified", "ha_matter_ws_unified", "multi_source_unified")


CLI_DIAGNOSTICS = "td-otbr-cli-networkdiag-fetch-all.json"
HA_DEVICES = "td-ha-matter-ws-devices-fetch-all.json"
HA_DIAGNOSTICS = "td-ha-matter-ws-diagnostics-fetch-all.json"
OTBR_COUNTERS = {
    "ifInErrors": 5, "ifOutErrors": 7, "ifInUcastPkts": 100, "ifInBroadcastPkts": 20,
    "ifInDiscards": 3, "ifOutUcastPkts": 60, "ifOutBroadcastPkts": 4, "ifOutDiscards": 2,
}


def seed(directory, dataset_id):
    if dataset_id == "multi_source_unified":
        for item in ("otbr_cli_unified", "otbr_restapi_unified", "ha_matter_ws_unified", "mdns_unified"):
            _seed(directory, item)
    else:
        _seed(directory, dataset_id)
    build_unified_dataset(directory, dataset_id)


def process(directory, store):
    """Store one check, and return it with whether it is new."""
    return process_check(directory, store)


def expect_device(store, network_id, device_id, label=None, state="expected"):
    set_cli_roster_device(
        store, network_id=network_id, device_id=device_id, label=label, state=state,
        label_supplied=label is not None,
    )


MISSING = "extaddr:8899aabbccddeeff"


def collection(directory, dataset_id, day, *, positive=False):
    _seed(directory, dataset_id)
    time = f"2026-01-{day:02d}T00:00:00+00:00"
    epoch = int(datetime.fromisoformat(time).timestamp() * 1_000_000_000)
    for item in _entry(dataset_id)["unified"]["inputs"]:
        path = directory / item["file"]
        if not path.exists():
            continue
        payload = json.loads(path.read_text())
        if item["role"] == "records":
            records = payload["data"] if isinstance(payload, dict) and "data" in payload else payload
            for record in records:
                record["sourceObservedAt"] = time
            if positive and "meshdiag-topology" in item["file"]:
                records.append({"extAddress": MISSING.removeprefix("extaddr:"),
                                "sourceObservedAt": time})
        elif item["role"] == "outcome":
            payload["completedAt"] = time
        _save(directory, item["file"], payload)
        os.utime(path, ns=(epoch, epoch))
    build_unified_dataset(directory, dataset_id)


def night(directory, store, day, *, positive=False):
    """Collect with OTBR CLI only, and store one check."""
    collection(directory, "otbr_cli_unified", day, positive=positive)
    build_unified_dataset(directory, "multi_source_unified", allow_partial=True)
    return process_check(directory, store)[0]


def test_check_is_stable_and_uses_only_original_evidence(tmp_path):
    seed(tmp_path, "multi_source_unified")
    before = {path.name: path.read_bytes() for path in tmp_path.glob("*.json")}
    store = SQLiteHealthStore(tmp_path / "hobat_v1.db")
    first, created = process(tmp_path, store)
    second, again = process(tmp_path, store)
    assert (created, again) == (True, False)
    assert first.observation.observation_id == second.observation.observation_id
    assert first.observation.observed_at == SOURCE_TIME and first.observation.devices
    assert all("unified" not in name and not name.startswith("td-mdns")
               for device in first.observation.devices for name in device.source_files)
    assert all("unified" not in source.filename for source in first.observation.sources)
    assert {path.name: path.read_bytes() for path in tmp_path.glob("*.json")} == before


def test_check_identity_never_changes(tmp_path):
    """A new ID would store the newest night a second time after an update.

    Only a deliberate change of the Unified recipe or its contract may change it.
    """
    seed(tmp_path, "multi_source_unified")
    assert build_check(tmp_path).observation.observation_id == "observation:599ceeae45ee3c147276486f"


@pytest.mark.parametrize("dataset_id", ["ha_matter_ws_unified", "multi_source_unified"])
def test_current_health_originals_apply_admission_without_projection_resurrection(tmp_path, dataset_id):
    if dataset_id == "multi_source_unified":
        for item in ("otbr_cli_unified", "otbr_restapi_unified", "mdns_unified"):
            _seed(tmp_path, item)
    _seed_ha_transport_members(tmp_path)
    build_unified_dataset(tmp_path, dataset_id)
    view = read_original_evidence(tmp_path, _entry(dataset_id))
    for filename, rows in view["rows"].items():
        if filename.startswith("td-ha-matter-ws-"):
            assert not any(row.get("matter", {}).get("matterId", "").endswith("-0000000000000002")
                           for row in rows)
    result = build_check(tmp_path, dataset_id=dataset_id)
    assert result.observation.devices


def test_ambiguous_rloc_aliases_do_not_create_cross_source_relationships():
    from td_health_processor import _normalize_samples

    filename = "td-otbr-cli-meshdiag-topology.json"
    dataset = replace(load_health_manifest().dataset("multi_source_unified"), files=(filename,))
    parent = {"extAddress": "1111111111111111", "children": [{"rloc16": "0x042a"}]}
    child = {"extAddress": "2222222222222222", "rloc16": "0x42a"}
    conflicting = {"extAddress": "3333333333333333", "rloc16": "0x042a"}
    _, links, _ = _normalize_samples(dataset, {filename: [parent, child]})
    assert len(links) == 1
    _, links, _ = _normalize_samples(dataset, {filename: [parent, child, conflicting]})
    assert links == ()


@pytest.mark.parametrize("case", ["matched", "ambiguous", "conflicting-child-rloc"])
def test_rest_child_table_relationship_requires_same_run_unique_identity(tmp_path, case):
    from test_td_unified_composition import _seed_rest_child_coverage

    table_child = {"childId": 42, "rloc16": "0x442a"}
    if case == "conflicting-child-rloc":
        table_child["rloc16"] = "0x442b"
    _seed_rest_child_coverage(tmp_path, child_table=[table_child], completed=True)
    _add_completed_rest_child(tmp_path, ambiguous=case == "ambiguous")
    report = build_unified_dataset(tmp_path, "multi_source_unified")
    [router] = report["coverage"]["restChildTableCoverage"]["routers"]
    assert router["childCount"] == 1
    assert router["resolvedChildCount"] == (case == "matched")
    result = build_check(tmp_path)
    link = next((item for item in result.observation.relationships
                 if item.from_device_id == "extaddr:8899aabbccddeeff"
                 and item.to_device_id == "extaddr:2222222222222222"), None)
    assert (link is not None) == (case == "matched")
    assert dict(result.facts.sources)["otbr-restapi"] == ("complete" if case == "matched" else "degraded")


def _add_completed_rest_child(directory, *, ambiguous=False):
    from test_td_restapi_diagnostic_recovery import _action

    diagnostic_file = "td-otbr-restapi-diagnostics-fetch-all.json"
    outcome_file = "td-otbr-restapi-diagnostics-fetch-all.outcome.json"
    outcome = json.loads((directory / outcome_file).read_text())
    child = {"id": "child-diagnostic", "extAddress": "2222222222222222",
             "rloc16": "0x442a", "created": "2026-10-30T11:00:01+00:00"}
    outcome["items"].append(child)
    outcome["deviceResults"].append({
        "deviceId": child["extAddress"], "role": "child", "status": "completed",
        "diagnosticId": child["id"], "action": _action(child["id"]),
    })
    if ambiguous:
        duplicate = {**child, "id": "other-diagnostic", "extAddress": "3333333333333333"}
        outcome["items"].append(duplicate)
        outcome["deviceResults"].append({
            "deviceId": duplicate["extAddress"], "role": "child", "status": "completed",
            "diagnosticId": duplicate["id"], "action": _action(duplicate["id"]),
        })
    _save(directory, diagnostic_file, outcome["items"])
    _save(directory, outcome_file, outcome)
    diagnostic_time = datetime(2026, 10, 30, 11, 0, 1, tzinfo=timezone.utc).timestamp()
    os.utime(directory / diagnostic_file, (diagnostic_time, diagnostic_time))


@pytest.mark.parametrize("case", ["projection", "tables", "reason", "cli-dependency"])
def test_rest_child_table_coverage_rejects_tampered_composition_report(tmp_path, case):
    from test_td_unified_composition import _seed_rest_child_coverage

    _seed_rest_child_coverage(tmp_path, completed=True)
    build_unified_dataset(tmp_path, "multi_source_unified")
    path = tmp_path / _entry("multi_source_unified")["unified"]["reportFile"]
    report = json.loads(path.read_text())
    coverage = report["coverage"]
    if case == "projection":
        coverage["restChildTableCoverage"]["routers"][0]["childCount"] += 1
    elif case == "tables":
        coverage["tablesNotProvided"].pop()
    elif case == "reason":
        coverage["healthReasons"].append("otbr-cli:uncovered-children:0x4400")
    else:
        coverage["sources"]["otbr-cli"]["coverage"]["healthReasons"].clear()
    path.write_text(json.dumps(report))
    with pytest.raises(HealthProcessingError, match="coverage|exemptions"):
        build_check(tmp_path)


@pytest.mark.parametrize("domain", ["otbr-restapi", "ha-matter-ws"])
def test_rest_child_coverage_cannot_hide_other_dependency_reasons(tmp_path, domain):
    from test_td_unified_composition import _seed_rest_child_coverage

    _seed_rest_child_coverage(tmp_path, completed=True)
    if domain == "otbr-restapi":
        filename = "td-otbr-restapi-mesh-diagnostics-fetch-all.outcome.json"
        _save(tmp_path, filename, {"deviceResults": [{"status": "completed"}],
                                   "partial": True, "completedAt": SOURCE_TIME})
    else:
        filename = "td-ha-matter-ws-collection.outcome.json"
        payload = json.loads((tmp_path / filename).read_text())
        payload["normalizedNodeCount"] += 1
        _save(tmp_path, filename, payload)
    report = build_unified_dataset(tmp_path, "multi_source_unified")
    reason = next(reason for reason in report["coverage"]["healthReasons"]
                  if reason.startswith(f"{domain}:"))
    assert report["healthState"] == "degraded"
    path = tmp_path / _entry("multi_source_unified")["unified"]["reportFile"]
    report = json.loads(path.read_text())
    report["coverage"]["healthReasons"].remove(reason)
    path.write_text(json.dumps(report))
    with pytest.raises(HealthProcessingError, match="coverage reasons changed"):
        build_check(tmp_path)


@pytest.mark.parametrize("damage", ["changed", "deleted", "scope", "outcome"])
def test_check_rejects_stale_evidence(tmp_path, damage):
    seed(tmp_path, "otbr_cli_unified")
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    if damage == "deleted":
        (tmp_path / filename).unlink()
    elif damage == "changed":
        (tmp_path / filename).write_text("[]")
    elif damage == "scope":
        (tmp_path / filename.replace(".json", ".network.json")).write_text("{}")
    else:
        (tmp_path / "td-otbr-cli-unified.outcome.json").write_text("{}")
    with pytest.raises(HealthProcessingError):
        build_check(tmp_path, dataset_id="otbr_cli_unified")


def test_roster_facts_have_original_field_authority_not_aggregate_rank(tmp_path):
    seed(tmp_path, "multi_source_unified")
    result = build_check(tmp_path)
    assert result.roster_facts
    assert all("unified" not in fact.source_file and not fact.source_file.startswith("td-mdns")
               for fact in result.roster_facts)
    ranks = load_health_manifest().roster_policy.sources
    assert all(fact.source_rank == ranks[fact.field_key][fact.source_file]
               for fact in result.roster_facts)


@pytest.mark.parametrize("dataset_id", ["otbr_cli_unified", "multi_source_unified"])
def test_cli_eui_roster_evidence_comes_from_original_diagnostic_row(tmp_path, dataset_id):
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    seed(tmp_path, dataset_id)
    _save(tmp_path, filename, [
        {"extAddress": "0011223344556677", "eui": "02:00:00:00:00:00:00:02",
         "sourceObservedAt": SOURCE_TIME},
        {"extAddress": "0011223344556688", "eui": "0000000000000000",
         "sourceObservedAt": SOURCE_TIME},
        {"eui": "0200000000000003", "sourceObservedAt": SOURCE_TIME},
    ])
    build_unified_dataset(tmp_path, dataset_id)
    result = build_check(tmp_path, dataset_id=dataset_id)
    assert [(f.device_id, f.value_json, f.source_file, f.source_rank)
            for f in result.roster_facts if f.field_key == "eui"] == [
        ("extaddr:0011223344556677", '"0200000000000002"', filename, 3),
    ]


@pytest.mark.parametrize("measured", [False, True])
def test_native_thread_measurements_preserve_zero_without_inventing_qualitative_samples(tmp_path, measured):
    _seed_ha(tmp_path)
    filename = "td-ha-matter-ws-network-topology.json"
    payload = json.loads((tmp_path / filename).read_text())
    graph = payload["topology"]
    graph["nodes"][1] = {
        "id": "second-router", "kind": "matter", "network_type": "thread",
        "ext_address": "8899aabbccddeeff", "ext_pan_id": NETWORK[7:], "role": "router",
    }
    link = {"source": "native-router", "target": "second-router",
            "network": "thread", "strength": "strong"}
    if measured:
        link.update(source_to_target={"strength": "strong", "lqi": 0},
                    target_to_source={"strength": "medium", "lqi": 2, "rssi": -70})
    graph["connections"] = [link]
    _save(tmp_path, filename, payload)
    build_unified_dataset(tmp_path, "ha_matter_ws_unified")
    result = build_check(tmp_path, dataset_id="ha_matter_ws_unified")
    native = [link for link in result.observation.relationships if filename in link.source_files]
    if measured:
        assert len(native) == 2
        forward = next(link for link in native if link.from_device_id == "extaddr:0011223344556677")
        assert (forward.link_quality_out, forward.link_quality_in, forward.last_rssi) == (0, 2, -70)
    else:
        assert native == []


def test_roster_allowlist_rejects_identity_service_and_aggregate_authority():
    from td_health_roster import extract_roster_facts
    dataset = load_health_manifest().dataset("multi_source_unified")
    for filename in ("td-merged-unified.json", "td-mdns-scopes-meshcop.json",
                     "td-otbr-cli-thread-network-info.json"):
        with pytest.raises(ValueError, match="allowlist"):
            extract_roster_facts(
                {"extAddress": "0011223344556677"}, filename=filename, dataset=dataset,
                policy=load_health_manifest().roster_policy, evidence_files=frozenset({filename}),
            )


def test_label_map_rows_are_not_presence_evidence(tmp_path):
    _save(tmp_path, "td-static-extaddr-device-label.json", [
        {"extAddress": MISSING.removeprefix("extaddr:"), "deviceLabel": "Only a name"},
    ])
    seed(tmp_path, "multi_source_unified")
    assert MISSING not in {device.device_id for device in build_check(tmp_path).observation.devices}


def test_ping_reachable_router_without_tables_is_expected_not_a_timeout(tmp_path):
    _seed(tmp_path, "otbr_cli_unified")
    silent = {"rloc16": "0x4400", "extAddress": "8899aabbccddeeff", "childTable": [],
              "childTableCount": 0, "error": {"type": "ResponseTimeout"},
              "tableAttempt": {"status": "timeout"}, "ping": {"status": "reply"},
              "targetIdentity": {"rloc16": "0x4400", "extAddress": "8899aabbccddeeff"},
              "sourceObservedAt": SOURCE_TIME}
    _save(tmp_path, "td-otbr-cli-meshdiag-router-childtables.json", [
        {"rloc16": "0x1000", "extAddress": "0011223344556677", "childTable": [],
         "tableAttempt": {"status": "success"}, "sourceObservedAt": SOURCE_TIME},
        silent,
    ])
    _save(tmp_path, "td-otbr-cli-networkdiag-fetch-all.json", [
        {"extAddress": "0011223344556677", "rloc16": "0x1000", "deviceLabel": "router",
         "sourceObservedAt": SOURCE_TIME},
        {"extAddress": "8899aabbccddeeff", "rloc16": "0x4400", "children": [],
         "networkDiagnosticStatus": "responded", "sourceObservedAt": SOURCE_TIME},
    ])
    report = build_unified_dataset(tmp_path, "otbr_cli_unified")
    assert report["healthState"] == "complete"

    def flags():
        metrics = build_check(tmp_path, dataset_id="otbr_cli_unified").observation.metrics
        return {metric.metric for metric in metrics if metric.device_id == "extaddr:8899aabbccddeeff"}

    assert "meshdiagTableNotProvided" in flags() and "diagnosticTimeout" not in flags()

    # Without a ping reply the same table gap stays a timeout.
    _save(tmp_path, "td-otbr-cli-meshdiag-router-childtables.json", [
        {**silent, "ping": {"status": "no-reply"}},
    ])
    build_unified_dataset(tmp_path, "otbr_cli_unified")
    assert "diagnosticTimeout" in flags() and "meshdiagTableNotProvided" not in flags()


def _edit_records(directory, filename, change):
    path = directory / filename
    records = json.loads(path.read_text())
    change(records)
    _save(directory, filename, records)


def _check_rows(store, observation_id):
    with closing(store._connect()) as connection:
        return (
            {row["source"]: row["state"] for row in connection.execute(
                "SELECT * FROM check_sources WHERE observation_id=? AND backfilled=0", (observation_id,))},
            [tuple(row) for row in connection.execute(
                "SELECT device_id, partition_id, ha_available FROM check_devices WHERE observation_id=?",
                (observation_id,))],
            {(row["metric"], row["source_file"]): row["value"] for row in connection.execute(
                "SELECT * FROM metric_samples WHERE observation_id=? AND metric LIKE 'mac%'",
                (observation_id,))},
        )


def test_check_stores_its_facts_and_purging_removes_them(tmp_path):
    seed(tmp_path, "multi_source_unified")
    _edit_records(tmp_path, CLI_DIAGNOSTICS, lambda records: records[0].update(
        macCounters=OTBR_COUNTERS, leaderData={"partitionId": 42},
    ))
    _edit_records(tmp_path, HA_DEVICES, lambda records: records[0].update(available=False))
    _save(tmp_path, HA_DIAGNOSTICS, [{
        "extAddress": "0011223344556677", "extPanId": NETWORK[7:], "sourceObservedAt": SOURCE_TIME,
        "matter": {"matterId": "1111222233334444-0000000000000001", "nodeId": 1},
        "macCounters": {"txRetryCount": 11, "rxErrFcsCount": 0},
    }])
    build_unified_dataset(tmp_path, "multi_source_unified")
    store = SQLiteHealthStore(tmp_path / "hobat_v1.db")
    check = process(tmp_path, store)[0].observation.observation_id
    states, devices, counters = _check_rows(store, check)
    assert states == dict.fromkeys(("otbr-cli", "otbr-restapi", "ha-matter-ws"), "complete")
    assert devices == [("extaddr:0011223344556677", 42, 0)]
    assert counters == {
        ("macChannelBusy", CLI_DIAGNOSTICS): 7, ("macFramesGivenUp", CLI_DIAGNOSTICS): 2,
        ("macFramesSent", CLI_DIAGNOSTICS): 64, ("macReceiveErrors", CLI_DIAGNOSTICS): 5,
        ("macFramesHeard", CLI_DIAGNOSTICS): 128,
        ("macRetries", HA_DIAGNOSTICS): 11, ("macDamagedFrames", HA_DIAGNOSTICS): 0,
    }
    assert store.purge_device("extaddr:0011223344556677").deleted["check_devices"] == 1
    assert store.purge_all().deleted["check_sources"] == 3


def test_check_records_each_source_separately(tmp_path):
    _seed(tmp_path, "otbr_cli_unified")
    build_unified_dataset(tmp_path, "otbr_cli_unified")
    build_unified_dataset(tmp_path, "multi_source_unified", allow_partial=True)
    store = SQLiteHealthStore(tmp_path / "hobat_v1.db")
    result = process(tmp_path, store)[0]
    assert result.observation.completeness.value == "partial"
    assert _check_rows(store, result.observation.observation_id)[0] == {
        "otbr-cli": "complete", "otbr-restapi": "missing", "ha-matter-ws": "missing",
    }

    final = tmp_path / CLI_DIAGNOSTICS
    checkpoint = _save(tmp_path, CLI_DIAGNOSTICS.replace(".json", ".partial.json"), [])
    newer = final.stat().st_mtime_ns + 1_000_000_000
    os.utime(checkpoint, ns=(newer, newer))
    fresh = SQLiteHealthStore(tmp_path / "fresh.db")
    result = process(tmp_path, fresh)[0]
    assert _check_rows(fresh, result.observation.observation_id)[0]["otbr-cli"] == "partial"


@pytest.mark.parametrize("change", [
    {"txErrCcaCount": None}, {"txErrCcaCount": -1}, {"txErrCcaCount": True}, {"txErrCcaCount": float("nan")},
])
def test_raw_counters_skip_values_a_device_did_not_report(change):
    from td_health_checks import raw_mac_counters

    counters = {
        "txErrCcaCount": 3, "txErrBusyChannelCount": 1, "txTotalCount": 50, "rxTotalCount": 90,
        "rxErrNoFrameCount": 1, "rxErrUnknownNeighborCount": 2, "rxErrInvalidSrcAddrCount": 3,
        "rxErrSecCount": 4, "rxErrFcsCount": 5, "rxErrOtherCount": 6, "txRetryCount": 8,
    }
    complete = {
        "macChannelBusy": 3, "macFramesGivenUp": 1, "macFramesSent": 50, "macReceiveErrors": 21,
        "macFramesHeard": 90, "macRetries": 8, "macDamagedFrames": 5,
    }
    assert raw_mac_counters(counters, HA_DEVICES) == complete
    del complete["macChannelBusy"]
    assert raw_mac_counters(counters | change, HA_DEVICES) == complete


def test_last_known_facts_need_only_one_complete_otbr_source(tmp_path):
    def known(store):
        with closing(store._connect()) as connection:
            return connection.execute("SELECT COUNT(*) FROM device_last_known").fetchone()[0]

    _seed(tmp_path, "otbr_cli_unified")
    build_unified_dataset(tmp_path, "otbr_cli_unified")
    build_unified_dataset(tmp_path, "multi_source_unified", allow_partial=True)
    store = SQLiteHealthStore(tmp_path / "hobat_v1.db")
    result = process(tmp_path, store)[0]
    assert result.observation.completeness.value == "partial" and known(store) > 0

    (tmp_path / CLI_DIAGNOSTICS).unlink()
    build_unified_dataset(tmp_path, "otbr_cli_unified", allow_partial=True)
    build_unified_dataset(tmp_path, "multi_source_unified", allow_partial=True)
    fresh = SQLiteHealthStore(tmp_path / "fresh.db")
    process(tmp_path, fresh)
    assert known(fresh) == 0


def test_sources_that_disagree_still_refresh_last_known_facts(tmp_path):
    """OTBR and Home Assistant often name a role differently; the fact must not freeze."""
    seed(tmp_path, "multi_source_unified")
    _edit_records(tmp_path, CLI_DIAGNOSTICS, lambda records: records[0].update(role="router"))
    rest = "td-otbr-restapi-devices-fetch.json"
    payload = json.loads((tmp_path / rest).read_text())
    (payload["data"] if isinstance(payload, dict) else payload)[0]["role"] = "leader"
    _save(tmp_path, rest, payload)
    build_unified_dataset(tmp_path, "multi_source_unified")
    store = SQLiteHealthStore(tmp_path / "hobat_v1.db")
    process(tmp_path, store)
    with closing(store._connect()) as connection:
        [role] = connection.execute(
            "SELECT value_json FROM device_last_known WHERE field_key='role'").fetchall()
    assert role["value_json"] in ('"router"', '"leader"')
