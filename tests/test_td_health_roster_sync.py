"""Automatic roster sync: follow address changes, enroll new devices, keep operator choices."""

import json
from contextlib import closing
from datetime import datetime, timezone

import pytest

import td_cli
import td_health_roster_mutation as mutation
from td_const import EXTADDR_DEVICE_LABEL_MAP_FILENAME
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_sqlite import ReassessmentBaselineUnavailable, SQLiteHealthStore
from test_td_health_unified import MISSING, NETWORK, collection, process, roster_history_seed

ROUTER = "extaddr:0011223344556677"
OLD, OLDER, NEW, OTHER = (f"extaddr:{digit * 16}" for digit in "1234")


@pytest.fixture
def store(tmp_path):
    return SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)


def write_map(directory, *rows):
    """Each row is (current device, label, previous devices...)."""
    (directory / EXTADDR_DEVICE_LABEL_MAP_FILENAME).write_text(json.dumps([{
        "extAddress": current[8:], "deviceLabel": label,
        "previousExtAddresses": [device[8:] for device in previous],
    } for current, label, *previous in rows]))


def run(directory, capsys, *args):
    code = td_cli.main(["--datadir", str(directory), "health", "roster", "--network", NETWORK, *args, "--json"])
    captured = capsys.readouterr()
    return code, json.loads(captured.out) if not code else captured.err


def sync(directory, capsys, *args):
    code, document = run(directory, capsys, "--sync", *args)
    assert code == 0, document
    return document


def set_state(directory, capsys, device, state, *args):
    code, document = run(directory, capsys, "--device", device[8:], "--state", state, *args)
    assert code == 0, document
    return document


def roster(store):
    return {row["device_id"]: row for row in store.expected_device_records(NETWORK)}


def dump(store):
    with closing(store._connect()) as connection:
        return tuple(connection.iterdump())


def night(directory, store, day, *, positive=False):
    collection(directory, "otbr_cli_unified", day, positive=positive)
    return process(directory, "otbr_cli_unified", store)


@pytest.mark.parametrize("state", ["expected", "intentionally-offline", "intermittent"])
def test_move_carries_state_and_reason_and_a_second_sync_writes_nothing(tmp_path, store, capsys, state):
    night(tmp_path, store, 1)
    set_state(tmp_path, capsys, OLD, state, "--reason", "Seasonal")
    other_network = "extpan:1111111111111111"
    store.upsert_expected_device(other_network, OLD, "Elsewhere", "expected")
    elsewhere = store.expected_device_records(other_network)
    write_map(tmp_path, (NEW, "Kitchen", OLD), (ROUTER, "Router"))

    before = dump(store)
    preview = sync(tmp_path, capsys)
    assert preview["counts"]["moved"] == 1 and preview["status"] == "evaluated"
    assert dump(store) == before

    applied = sync(tmp_path, capsys, "--apply")
    assert applied["actions"] == preview["actions"]
    assert [item["datasetId"] for item in applied["reassessment"]] == ["otbr_cli_unified"]
    rows = roster(store)
    assert (rows[NEW]["roster_state"], rows[NEW]["reason"], rows[NEW]["change_source"]) == (
        state, "Seasonal", "sync")
    assert (rows[NEW]["expected_since"] is not None) == (state == "expected")
    assert (rows[OLD]["roster_state"], rows[OLD]["reason"]) == ("retired", f"Moved to {NEW}")
    with closing(store._connect()) as connection:
        events = connection.execute(
            """SELECT device_id, from_state, to_state, reason FROM roster_lifecycle_events
               WHERE origin='sync' ORDER BY network_revision"""
        ).fetchall()
    assert [tuple(event) for event in events] == [
        (NEW, None, state, "Seasonal"), (OLD, state, "retired", f"Moved to {NEW}"),
    ]
    assert store.expected_device_records(other_network) == elsewhere
    after = dump(store)
    assert sync(tmp_path, capsys, "--apply")["status"] == "no-change"
    assert dump(store) == after


def test_operator_entry_at_the_new_address_wins(tmp_path, store, capsys):
    set_state(tmp_path, capsys, OLD, "expected")
    set_state(tmp_path, capsys, NEW, "intermittent", "--reason", "Mine")
    write_map(tmp_path, (NEW, "Kitchen", OLD))
    kept = roster(store)[NEW]
    assert sync(tmp_path, capsys, "--apply")["actions"][0]["result"] == "operator-entry-kept"
    assert roster(store)[NEW] == kept
    assert roster(store)[OLD]["roster_state"] == "retired"


def test_naming_the_state_of_an_automatic_entry_makes_it_an_operator_choice(tmp_path, store, capsys):
    for day in (1, 2):
        night(tmp_path, store, day, positive=True)
    write_map(tmp_path)
    sync(tmp_path, capsys, "--apply")
    automatic = roster(store)[MISSING]
    set_state(tmp_path, capsys, MISSING, "expected")
    claimed = roster(store)[MISSING]
    assert claimed["change_source"] == "cli"
    assert [claimed[key] for key in ("expected_since", "reason")] == [
        automatic[key] for key in ("expected_since", "reason")]
    set_state(tmp_path, capsys, OLD, "intentionally-offline")
    write_map(tmp_path, (MISSING, "Sensor", OLD))
    sync(tmp_path, capsys, "--apply")
    assert roster(store)[MISSING] == claimed


def test_move_carries_the_reason_onto_an_automatic_entry_in_the_same_state(tmp_path, store, capsys):
    for day in (1, 2):
        night(tmp_path, store, day, positive=True)
    write_map(tmp_path)
    sync(tmp_path, capsys, "--apply")
    enrolled = roster(store)[MISSING]
    set_state(tmp_path, capsys, OLD, "expected", "--reason", "Seasonal")
    write_map(tmp_path, (MISSING, "Sensor", OLD))
    sync(tmp_path, capsys, "--apply")
    moved = roster(store)[MISSING]
    assert (moved["reason"], moved["expected_since"]) == ("Seasonal", enrolled["expected_since"])


def test_device_returning_to_an_old_address_becomes_active_there(tmp_path, store, capsys):
    set_state(tmp_path, capsys, OLD, "expected")
    write_map(tmp_path, (NEW, "Kitchen", OLD))
    sync(tmp_path, capsys, "--apply")
    first = roster(store)[NEW]["expected_since"]
    write_map(tmp_path, (OLD, "Kitchen", NEW))
    sync(tmp_path, capsys, "--apply")
    rows = roster(store)
    assert (rows[OLD]["roster_state"], rows[NEW]["roster_state"]) == ("expected", "retired")
    assert rows[OLD]["reason"] is None and rows[OLD]["expected_since"] > first


def test_latest_of_several_old_entries_replaces_an_automatic_one(tmp_path, store, capsys):
    for day in (1, 2):
        night(tmp_path, store, day, positive=True)
    set_state(tmp_path, capsys, OLDER, "expected")
    set_state(tmp_path, capsys, OLD, "intentionally-offline")
    write_map(tmp_path, (ROUTER, "Router"))
    sync(tmp_path, capsys, "--apply")
    assert roster(store)[MISSING]["roster_state"] == "expected"

    write_map(tmp_path, (ROUTER, "Router"), (MISSING, "Sensor", OLDER, OLD))
    document = sync(tmp_path, capsys, "--apply")
    assert document["counts"]["moved"] == 1
    assert document["actions"][0]["previousDeviceIds"] == [OLD, OLDER]
    rows = roster(store)
    assert rows[MISSING]["roster_state"] == "intentionally-offline"
    assert {rows[OLD]["roster_state"], rows[OLDER]["roster_state"]} == {"retired"}


def test_device_is_enrolled_on_its_second_night_then_missing_then_offline(
    tmp_path, store, capsys, monkeypatch,
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.current

    monkeypatch.setattr(mutation, "datetime", Clock)
    findings = []
    for day in (1, 2, 3, 4):
        result = night(tmp_path, store, day, positive=day <= 2)
        findings.append({finding.rule_id for finding in result.assessment.findings
                         if MISSING in finding.device_ids
                         and finding.rule_id in ("device.missing", "device.offline")})
        Clock.current = Clock(2026, 1, day, 6, tzinfo=timezone.utc)
        document = sync(tmp_path, capsys, "--apply")
        assert document["counts"]["enrolled"] == (2 if day == 2 else 0)
        assert (MISSING in roster(store)) == (day >= 2)
    assert findings == [set(), set(), {"device.missing"}, {"device.offline"}]


def test_only_complete_otbr_collections_enroll(tmp_path, capsys):
    """Multi-source rows share OTBR evidence but also hold devices OTBR did not see."""
    store, _ = roster_history_seed(
        tmp_path, days=2, datasets=("otbr_cli_unified", "ha_matter_ws_unified", "multi_source_unified"),
    )
    with closing(store._connect()) as connection, connection:
        connection.execute("INSERT INTO devices VALUES (?, ?)", (NEW, NEW[8:]))
        columns = [row["name"] for row in connection.execute("PRAGMA table_info(device_samples)")]
        values = ", ".join("?" if name == "device_id" else name for name in columns)
        connection.execute(
            f"""INSERT INTO device_samples({', '.join(columns)}) SELECT {values} FROM device_samples
                WHERE observation_id IN (SELECT observation_id FROM observations
                                         WHERE datasource_id IN ('multi-source', 'ha-matter-ws'))""",
            (NEW,))
    write_map(tmp_path, (NEW, "HA only"), (OLD, "Never seen"))
    assert [item["deviceId"] for item in sync(tmp_path, capsys)["actions"]] == [ROUTER]

    write_map(tmp_path, (OLD, "Moved", ROUTER))
    assert sync(tmp_path, capsys)["actions"] == []

    write_map(tmp_path)
    with closing(store._connect()) as connection, connection:
        connection.execute(
            """UPDATE observations SET completeness='degraded' WHERE observation_id=(
                 SELECT observation_id FROM observations WHERE datasource_id='otbr-cli' LIMIT 1)""")
    assert sync(tmp_path, capsys)["actions"] == []


def test_operator_retired_device_and_long_unseen_device_only_get_hints(tmp_path, store, capsys):
    for day in (1, 2):
        night(tmp_path, store, day, positive=True)
    set_state(tmp_path, capsys, ROUTER, "retired")
    set_state(tmp_path, capsys, MISSING, "expected")
    set_state(tmp_path, capsys, OLD, "expected")
    write_map(tmp_path)
    before = roster(store)
    document = sync(tmp_path, capsys, "--apply")
    assert document["actions"] == []
    # OLD was never seen, so there is no date to base a hint on.
    assert {item["deviceId"]: item["hint"] for item in document["hints"]} == {
        ROUTER: "retired-but-online", MISSING: "consider-retiring",
    }
    assert roster(store) == before


def test_last_seen_ignores_facts_frozen_under_another_roster_policy(tmp_path, store, capsys):
    night(tmp_path, store, 1)
    set_state(tmp_path, capsys, ROUTER, "expected")
    write_map(tmp_path)
    with closing(store._connect()) as connection, connection:
        connection.execute("DELETE FROM observations")
    assert [item["deviceId"] for item in sync(tmp_path, capsys)["hints"]] == [ROUTER]
    with closing(store._connect()) as connection, connection:
        connection.execute("UPDATE device_last_known SET roster_policy_digest='older'")
    assert sync(tmp_path, capsys)["hints"] == []


@pytest.mark.parametrize("error", [
    RuntimeError("injected"), ReassessmentBaselineUnavailable("baseline"),
])
def test_failed_reassessment_rolls_back_every_change(tmp_path, store, capsys, monkeypatch, error):
    for day in (1, 2):
        night(tmp_path, store, day, positive=True)
    set_state(tmp_path, capsys, OLD, "expected")
    write_map(tmp_path, (NEW, "Kitchen", OLD))
    before = dump(store)

    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(SQLiteHealthStore, "_reassess_network", fail)
    code, message = run(tmp_path, capsys, "--sync", "--apply")
    assert code == 1
    assert isinstance(error, RuntimeError) or "process-dataset --dataset all" in message
    assert dump(store) == before


@pytest.mark.parametrize("content", ["{", "{}", json.dumps([
    {"extAddress": NEW[8:], "deviceLabel": "A", "previousExtAddresses": [OLD[8:]]},
    {"extAddress": OLD[8:], "deviceLabel": "B"},
])])
def test_invalid_label_map_stops_the_sync(tmp_path, store, capsys, content):
    for day in (1, 2):
        night(tmp_path, store, day)
    (tmp_path / EXTADDR_DEVICE_LABEL_MAP_FILENAME).write_text(content)
    before = dump(store)
    assert run(tmp_path, capsys, "--sync", "--apply")[0] == 1
    assert dump(store) == before


def test_sync_without_a_database_succeeds_and_does_not_create_one(tmp_path, capsys):
    for args in ((), ("--apply",)):
        assert td_cli.main(["--datadir", str(tmp_path), "health", "roster", "--sync", *args, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["status"] == "no-database"
    assert run(tmp_path, capsys)[1]["devices"] == []
    assert run(tmp_path, capsys, "--device", OLD[8:], "--state", "expected")[0] == 1
    assert not (tmp_path / HOBAT_DATABASE_FILENAME).exists()


@pytest.mark.parametrize("args", [
    ["--apply"], ["--device", OLD[8:]], ["--state", "expected"], ["--reason", "x"],
    ["--sync", "--device", OLD[8:], "--state", "expected"], ["--sync", "--network", "bad"],
])
def test_roster_command_rejects_incomplete_options(tmp_path, args):
    import td_health_cli

    with pytest.raises(SystemExit) as error:
        td_health_cli.main(["--datadir", str(tmp_path), "roster", *args])
    assert error.value.code == 2


def test_roster_list_uses_label_map_names_and_survives_malformed_ones(tmp_path, store, capsys):
    store.upsert_expected_device(NETWORK, OLD, "Stored name", "expected")
    write_map(tmp_path, (NEW, "Kitchen", OLD))
    document = run(tmp_path, capsys)[1]
    assert [(row["label"], row["display_label"]) for row in document["devices"]] == [("Stored name", "Kitchen")]
    (tmp_path / EXTADDR_DEVICE_LABEL_MAP_FILENAME).write_text(
        json.dumps([{"extAddress": OLD[8:], "deviceLabel": 42}]))
    assert set_state(tmp_path, capsys, OLD, "retired")["devices"][0]["display_label"] == "Stored name"


def test_sync_table_shows_both_addresses(tmp_path, store, capsys):
    store.upsert_expected_device(NETWORK, OLD, "Stored name", "expected")
    write_map(tmp_path, (NEW, "Kitchen", OLD))
    assert td_cli.main(["--datadir", str(tmp_path), "health", "roster", "--sync", "--network", NETWORK]) == 0
    output = capsys.readouterr().out
    assert f"{OLD[8:]} → {NEW[8:]}" in output and "Preview only" in output


def test_moved_device_has_one_name_and_identity_in_roster_findings_and_comparisons(tmp_path, capsys):
    from td_health_read import TDHealthReadService

    store, results = roster_history_seed(tmp_path, days=1, datasets=(
        "otbr_cli_unified", "otbr_restapi_unified", "ha_matter_ws_unified", "multi_source_unified",
    ))
    set_state(tmp_path, capsys, MISSING, "expected")
    store.upsert_expected_device(NETWORK, ROUTER, "Stored name")
    write_map(tmp_path, (ROUTER, "Hallway", MISSING), (OTHER, "Attic"))
    service = TDHealthReadService(tmp_path)

    def listed(presence="all"):
        page = service.roster(network_id=NETWORK, presence=presence,
                              assessment_id=results["otbr_cli_unified"].assessment.assessment_id)
        assert page["total"] == len(page["devices"])
        return {device["deviceId"]: device["displayLabel"] for device in page["devices"]}

    assert MISSING not in listed() and listed()[ROUTER] == "Hallway"
    # A hidden address still counts as its device when another device shares the name.
    store.upsert_expected_device(NETWORK, OTHER, None)
    store.upsert_expected_device(NETWORK, OLD, None)
    write_map(tmp_path, (ROUTER, "Hallway", MISSING), (NEW, "Attic", OLD), (OTHER, "Attic"))
    assert OLD not in listed()
    assert listed()[OTHER] == service._resolve_comparison_device_labels(
        network_id=NETWORK, device_ids=[OTHER])[OTHER] == "Attic · 44444444 (duplicate label)"
    detail = service.roster_device(network_id=NETWORK, device_id=ROUTER)
    assert detail["previousDeviceIds"] == [MISSING] and detail["proposedEnrollmentLabel"] == "Hallway"
    assert service.roster_device(network_id=NETWORK, device_id=MISSING)["currentDeviceId"] == ROUTER
    assert service._resolve_comparison_device_labels(
        network_id=NETWORK, device_ids=[ROUTER, MISSING]) == {ROUTER: "Hallway", MISSING: "Hallway"}
    old = results["otbr_cli_unified"].assessment.assessment_id
    endpoints = [endpoint for finding in service.assessment(assessment_id=old, grouped=False)["findings"]
                 for endpoint in finding["endpoints"]]
    assert {"deviceId": MISSING, "displayName": "Hallway"} in endpoints

    sync(tmp_path, capsys, "--apply")
    for dataset_id in results:
        current = service.assessment(dataset_id=dataset_id, network_id=NETWORK, grouped=False)
        assert not any(MISSING in finding["deviceIds"] for finding in current["findings"]
                       if finding["ruleId"] in ("device.missing", "device.offline"))


@pytest.mark.parametrize("same_device", [True, False])
def test_identity_conflict_is_hidden_only_between_addresses_of_one_device(
    tmp_path, store, same_device,
):
    from td_health_manifest import load_health_manifest
    from td_health_read import TDHealthReadService

    night(tmp_path, store, 1)
    now = datetime.now(timezone.utc).isoformat()
    policy = load_health_manifest().roster_policy
    with closing(store._connect()) as connection, connection:
        connection.execute("DELETE FROM device_last_known")
        for device in (OLD, NEW):
            connection.execute(
                """INSERT INTO device_last_known
                   (network_id, device_id, field_key, value_json, value_class, source_file, observation_id,
                    source_observed_at, roster_policy_digest, source_rank, confidence, conflict_state)
                   SELECT ?, ?, 'eui', '"aaaaaaaaaaaaaaaa"', 'stable', 'x.json', observation_id,
                          ?, ?, 1, 'high', 'none' FROM observations LIMIT 1""",
                (NETWORK, device, now, policy.digest))
        store._refresh_alias_conflicts(connection, NETWORK)
    write_map(tmp_path, *([(NEW, "Desk", OLD)] if same_device else [(NEW, "Desk"), (OLD, "Desk")]))
    device = TDHealthReadService(tmp_path).roster_device(network_id=NETWORK, device_id=NEW)
    assert device["fields"]["eui"]["conflictState"] == ("none" if same_device else "alias-collision")
    assert device["labelAmbiguity"] == ("none" if same_device else "duplicate label")


def test_stored_eui_aliases_remain_readable(tmp_path, store):
    from td_health_read import TDHealthReadService

    night(tmp_path, store, 1)
    service = TDHealthReadService(tmp_path)
    with closing(store._connect()) as connection, connection:
        connection.execute("DELETE FROM device_last_known WHERE field_key='eui'")
        connection.execute("INSERT INTO roster_eui_aliases VALUES (?, ?, 'aaaaaaaaaaaaaaaa', '{}')",
                           (NETWORK, ROUTER))
    device = service.roster_device(network_id=NETWORK, device_id=ROUTER)
    assert device["fields"]["eui"]["value"] == "aaaaaaaaaaaaaaaa"
    assert device["euiAlias"]["state"] == "imported"
    with closing(store._connect()) as connection, connection:
        connection.execute(
            """INSERT INTO device_last_known
               (network_id, device_id, field_key, value_json, value_class, observation_id, confidence,
                conflict_state)
               VALUES (?, ?, 'eui', '"bbbbbbbbbbbbbbbb"', 'alias', 'fixture', 'high', 'none')""",
            (NETWORK, ROUTER))
    device = service.roster_device(network_id=NETWORK, device_id=ROUTER)
    assert device["fields"]["eui"]["value"] == "bbbbbbbbbbbbbbbb"
    assert device["euiAlias"]["state"] == "different-admitted-eui"
