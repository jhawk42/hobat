from __future__ import annotations

import inspect
import logging
import json
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

import otbr_cli_meshdiag_childip6 as childip6
import otbr_cli_meshdiag_childtable as childtable
import otbr_cli_meshdiag_routerneighbortable as neighbortable
import otbr_cli_meshdiag_topology as meshdiag_topology
import otbr_cli_networkdiag_topology as networkdiag
import otbr_cli_router_table as router_table
import otbr_cli_thread_network_info as thread_info
import otbr_cli_bbr as bbr
import util_data
from otbr_cli_util import (
    classify_meshdiag_router_table,
    meshdiag_collection_outcome,
    meshdiag_router_table_summary,
)
from util_data import CollectionStatus
from td_const import (
    OTBR_CLI_MESHDIAG_ROUTER_CHILDIP6_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME,
    OTBR_CLI_ROUTER_TABLE_FILENAME,
    OTBR_CLI_THREAD_NETWORK_INFO_FILENAME,
)


def _checkpoint_timeline(path):
    return {row["extAddress"] for row in json.loads(path.read_text())} if path.exists() else set()


def _nodes_reply(rloc, last_byte, with_ipv6, with_eui=False, *, responder=None):
    ext = f"00112233445566{last_byte:02x}"
    payload = f"0008{ext}0102{rloc:04x}020100"
    if with_ipv6:
        payload += "0810fd000000000000000000000000000001"
    if with_eui:
        payload += "17088899aabbccddeeff"
    responder = responder or f"fd00::4:{rloc:x}"
    return (
        f"DIAG_GET.rsp/ans from {responder}: {payload}\n"
        f"Ext Address: {ext}\nRloc16: 0x{rloc:04x}\n"
        "Mode:\n    RxOnWhenIdle: 0\n    DeviceType: 0\n    NetworkData: 0\n"
        + ("IP6 Address List:\n    - fd00::1\n" if with_ipv6 else "")
        + ("EUI64: 8899aabbccddeeff\n" if with_eui else "")
    )


@pytest.mark.parametrize("mode", ["responded", "empty", "mismatch"])
def test_multicast_nodes_standalone(monkeypatch, tmp_path, caplog, mode):
    prefix = "fdde:ad00:beef::/64"
    group = "ff33:40:fdde:ad00:beef:0:0:1"
    ladder = ["0 1 2 8 23", "0 1 2 8", "0 1 2"]
    commands = []
    output = tmp_path / OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME
    output.write_text('[{"previous":true}]')
    checkpoint = tmp_path / output.name.replace(".json", ".partial.json")

    def exec_command(command):
        commands.append(command)
        if mode == "empty":
            return "Done"
        return {
            ladder[0]: _nodes_reply(0x1001, 0x77, True, True) * 2,
            ladder[1]: _nodes_reply(0x1001, 0x77, True) + _nodes_reply(0x1002, 0x78, True),
            ladder[2]: _nodes_reply(0x1001, 0x77, False) + _nodes_reply(0x1002, 0x78, False),
        }[command.split(maxsplit=3)[3]]

    monkeypatch.setattr(networkdiag.util_network, "fetch_thread_network_info", lambda: {
        "prefix_meshlocal": prefix,
        "mesh_local_prefix": "fd00::/64" if mode == "mismatch" else prefix,
    })
    monkeypatch.setattr(networkdiag, "fetch_and_parse_router_table", lambda _: [])
    monkeypatch.setattr(networkdiag, "_collect_primary_bbr_observation", lambda: {})
    monkeypatch.setattr(networkdiag.util_ot_ctl, "exec_ot_ctl", exec_command)
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _: None)
    caplog.set_level(logging.INFO)

    rc = networkdiag.main(["multicast-nodes", "--datadir", str(tmp_path)])
    if mode == "mismatch":
        assert rc != 0
        assert not commands
        assert 'reason_code="prefix-mismatch"' in caplog.text
    else:
        assert rc == 0
        assert commands == [f"networkdiagnostic get {group} {tlvs}" for tlvs in ladder]
    if mode != "responded":
        assert json.loads(output.read_text()) == [{"previous": True}]
        assert not checkpoint.exists()
        if mode == "empty":
            assert 'final="retained_previous"' in caplog.text
        return
    rows = json.loads(output.read_text())
    assert len(rows) == 2
    by_rloc = {row["rloc16"]: row for row in rows}
    assert by_rloc["0x1001"]["eui"] == "8899aabbccddeeff"
    assert by_rloc["0x1002"]["eui"] is None
    for row in rows:
        assert row["ipv6Addresses"] == ["fd00::1"]
        assert row["multicastGroup"] == group
        assert row["groupKind"] == "all-thread-nodes"
        assert row["meshLocalPrefix"] == prefix
        assert row["tlvLadder"] == ladder
        assert row["coverage"] == "observed-responders-only"
        assert row["tlvRequestValues"] == "0 1 2 8 23"
    assert len(json.loads(checkpoint.read_text())) == 2


@pytest.mark.parametrize(
    "mode", ["default", "opt-out", "hybrid", "unresolved", "detail", "fallback"]
)
def test_fetch_all_multicast_nodes_sequence_and_coverage(monkeypatch, caplog, tmp_path, mode):
    prefix = "fd00::/64"
    group = "ff33:40:fd00:0:0:0:0:1"
    commands = []
    execution_order = []
    parent = "0x1000"
    output = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    checkpoint = output.with_name(output.stem + ".partial.json")
    timeline = []
    mtimes = []
    detailed = "0 1 2 23 8 4 6 24 25 26 27 28 5 16 9 34"

    def routers(_, topology_map, extaddr_to_rloc, *args, **kwargs):
        topology_map[parent] = {
            "rloc16": parent, "extaddr": "0011223344556670",
            "children": [{"rloc16": "0x1001"}, {"rloc16": "0x1002"}],
        }
        extaddr_to_rloc["0011223344556670"] = parent
        return [], [parent], {}

    def exec_command(command):
        commands.append(command)
        execution_order.append(command)
        timeline.append(_checkpoint_timeline(checkpoint))
        mtimes.append(checkpoint.stat().st_mtime_ns if checkpoint.exists() else None)
        _, _, target, tlvs = command.split(maxsplit=3)
        if target == "ff03::1":
            if tlvs == detailed:
                return _nodes_reply(0x1401, 0x7a, True)
            if mode == "fallback" and tlvs == "0 1 2 8":
                return _nodes_reply(0x1000, 0x70, True) + _nodes_reply(0x1400, 0x79, True)
            return "Done"
        if target == group:
            if mode == "fallback":
                return "Done"
            return {
                "0 1 2 8 23": "Done",
                "0 1 2 8": _nodes_reply(0x1000, 0x70, True) + _nodes_reply(0x1001, 0x77, True),
                "0 1 2": _nodes_reply(0x1002, 0x78, False),
            }[tlvs]
        rloc = int(target.rsplit(":", 1)[1], 16)
        return _nodes_reply(
            rloc, {0x1000: 0x70, 0x1001: 0x77, 0x1002: 0x78}[rloc], True, responder=target,
        )

    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_router_table", routers)
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_meshdiag_topology", lambda *a, **k: [])
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_ipv6_addresses", lambda _: {})
    monkeypatch.setattr(networkdiag, "_collect_primary_bbr_observation", lambda: {})
    resolve_group = networkdiag.util_network.resolve_all_thread_nodes_group

    def track_group_resolution(info):
        execution_order.append("resolve-ff33")
        return resolve_group(info)

    monkeypatch.setattr(
        networkdiag.util_network, "resolve_all_thread_nodes_group",
        track_group_resolution,
    )
    monkeypatch.setattr(networkdiag.util_ot_ctl, "exec_ot_ctl", exec_command)
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _: None)
    caplog.set_level(logging.INFO)

    info = {
        "prefix_meshlocal": prefix,
        "mesh_local_prefix": "fd01::/64" if mode == "unresolved" else prefix,
        "prefix_meshlocal_ipv6addr_prefix": "fd00::",
    }
    if mode in {"default", "opt-out"}:
        monkeypatch.setattr(networkdiag.util_network, "fetch_thread_network_info", lambda: info)
        opts = ["--no-multicast-nodes"] if mode == "opt-out" else []
        assert networkdiag.main(["fetch-all", *opts, "--datadir", str(tmp_path)]) == 0
    else:
        networkdiag.fetch_network_diag_topology(
            {}, info, td_data_dir=tmp_path, multicast_nodes=True,
            child_fetch_detail_mode_default=mode == "detail",
        )
    multicast_enabled = mode in {"default", "hybrid", "detail", "fallback"}
    hybrid = mode in {"default", "hybrid", "detail"}
    if multicast_enabled or mode == "unresolved":
        assert execution_order[0] == "resolve-ff33"
    else:
        assert execution_order == commands
    ff03_ladder = (
        [detailed, "0 1 2 28"]
        if multicast_enabled
        else [detailed, "0 1 2 8", "0 1 2 28", "0 1 2"]
    )
    expected = [
        f"networkdiagnostic get ff03::1 {tlvs}" for tlvs in ff03_ladder
    ]
    if multicast_enabled:
        expected += [f"networkdiagnostic get {group} {tlvs}"
                     for tlvs in ["0 1 2 8 23", "0 1 2 8", "0 1 2"]]
    if mode == "fallback":
        expected += ["networkdiagnostic get ff03::1 0 1 2 8",
                     "networkdiagnostic get ff03::1 0 1 2"]
        assert "ff03_fallback_ran=true" in caplog.text
        assert "ff03_tlv_ladder=" in caplog.text
        assert "ff03_fallback_ran" in caplog.text
        assert "retrying ff03 levels 480 and 460" in caplog.text
        ff03_snapshot = json.loads(
            (tmp_path / OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME).read_text()
        )
        assert any(row["rloc16"] == "0x1000" for row in ff03_snapshot)
    roster = {"0011223344556670", "001122334455667a"}
    assert timeline[1] == roster
    if hybrid:
        assert timeline[2:5] == [roster, roster, roster | {"0011223344556677"}]
        assert mtimes[3] == mtimes[2]
        assert 'stage="multicast-nodes"' in caplog.text
        assert 'disposition="unchanged"' in caplog.text
        assert timeline[5] == roster | {"0011223344556677", "0011223344556678"}
        assert timeline[5] == _checkpoint_timeline(checkpoint)
        if mode == "default":
            assert timeline[5] == _checkpoint_timeline(output)
        assert "multicast_fast_skips=1" in caplog.text
        assert "multicast_nodes_responders=3" in caplog.text
    elif mode == "fallback":
        assert timeline[5:7] == [roster, roster | {"0011223344556679"}]
        assert "multicast_nodes_responders=0" in caplog.text
        assert "ff03_fallback_ran=true" in caplog.text
        assert "ff03_fallback_responders=2" in caplog.text
    summaries = [
        record.getMessage() for record in caplog.records
        if 'event="collector_summary"' in record.getMessage()
        and 'command="networkdiag fetch-all"' in record.getMessage()
        and 'stage="multicast-network"' in record.getMessage()
    ]
    expected_logged_ladder = ff03_ladder + (
        ["0 1 2 8", "0 1 2"] if mode == "fallback" else []
    )
    expected_ladder = json.dumps(expected_logged_ladder, separators=(",", ":"))
    assert f"ff03_tlv_ladder={expected_ladder}" in summaries[-1]
    if mode != "fallback":
        expected += [f"networkdiagnostic get fd00::1000 {detailed}"]
    if not multicast_enabled:
        expected += ["networkdiagnostic get fd00::1001 0 1 2 8 23"]
    if mode == "detail":
        assert commands[len(expected)].startswith("networkdiagnostic get fd00::1001 ")
        assert not any(command == "networkdiagnostic get fd00::1001 0 1 2 8 23" for command in commands)
        assert commands[:len(expected)] == expected
        assert "networkdiagnostic get fd00::1002 0 1 2 8 23" in commands
    else:
        expected_children = (
            ["networkdiagnostic get fd00::1002 0 1 2 8 23"]
            if mode != "fallback"
            else ["networkdiagnostic get fd00::1001 0 1 2 8 23",
                  "networkdiagnostic get fd00::1002 0 1 2 8 23"]
        )
        assert commands == expected + expected_children
    assert (tmp_path / OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME).exists() == hybrid
    if mode == "unresolved":
        assert "multicast_nodes_ran=false" in caplog.text
        assert 'reason_code="prefix-mismatch"' in caplog.text


def test_aggregate_checkpoint_matches_cli_merge_on_identity_changes(tmp_path, caplog, monkeypatch):
    a, b, c = ("00112233445566" + suffix for suffix in ("77", "78", "79"))
    topology = {"0x1001": {"rloc16": "0x1001", "extaddr": "found-0x1001"}}
    owners = {}
    path = tmp_path / "td-otbr-cli-networkdiag-fetch-all.partial.json"
    checkpoint = networkdiag._AggregateCheckpoint(topology, owners, path, None)
    caplog.set_level(logging.INFO)

    def fail_write(*args, **kwargs):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(networkdiag, "save_json_atomic", fail_write)
        with pytest.raises(OSError, match="disk full"):
            checkpoint.save("multicast")
    assert not path.exists()
    checkpoint.save("multicast")
    assert json.loads(path.read_text())[0]["rloc16"] == "0x1001"
    original_mtime = path.stat().st_mtime_ns
    topology["0x1001"]["unserialized_field"] = True
    checkpoint.save("multicast")
    assert path.stat().st_mtime_ns == original_mtime

    promoted = {"rloc16": "0x1001", "extaddr": a}
    checkpoint.overlay([promoted], "multicast-network")
    assert _checkpoint_timeline(path) == {a}
    assert topology["0x1001"]["extaddr"] == "found-0x1001"
    networkdiag._upsert_device_record(topology, promoted, owners)

    moved = {"rloc16": "0x1002", "extaddr": a}
    first = {"rloc16": "0x1003", "extaddr": b}
    second = {"rloc16": "0x1003", "extaddr": c}
    checkpoint.overlay([moved, first], "multicast-nodes")
    assert _checkpoint_timeline(path) == {a, b}
    checkpoint.overlay([moved, first, second], "multicast-nodes")
    assert _checkpoint_timeline(path) == {a, c}
    assert 'records=1 disposition="withdrawn"' in caplog.text

    for record in (moved, second):
        networkdiag._upsert_device_record(topology, record, owners)
    final = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    networkdiag.save_topology_to_json_file(topology, final)
    assert _checkpoint_timeline(path) == _checkpoint_timeline(final)


@dataclass(frozen=True)
class CollectorCase:
    module: object
    collector_name: str
    filename: str
    payload: object
    saved_payload: object


COLLECTOR_CASES = (
    CollectorCase(thread_info, "collect_thread_network_info", OTBR_CLI_THREAD_NETWORK_INFO_FILENAME, {"network_name": "test"}, {"networkName": "test"}),
    CollectorCase(router_table, "fetch_and_parse_router_table", OTBR_CLI_ROUTER_TABLE_FILENAME, [{"router_id": "0x01"}], [{"routerId": "0x01"}]),
    CollectorCase(meshdiag_topology, "get_meshdiag_topology", OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME, [{"router_id": "0x01"}], [{"routerId": 1}]),
    CollectorCase(neighbortable, "fetch_all_meshdiag_router_neighbor_tables", OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME, [{"router_neighbor_table_count": 1}], [{"routerNeighborsCount": 1}]),
    CollectorCase(childtable, "fetch_all_meshdiag_child_tables", OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME, [{"router_child_table_count": 1}], [{"childTableCount": 1}]),
    CollectorCase(childip6, "fetch_all_meshdiag_child_ip6_tables", OTBR_CLI_MESHDIAG_ROUTER_CHILDIP6_FILENAME, [{"router_child_ip6_table_count": 1}], [{"childIp6TableCount": 1}]),
)


def _structured_events(caplog, name=None):
    events = []
    for record in caplog.records:
        if record.levelno != logging.INFO:
            continue
        fields = {}
        for key, value in re.findall(
            r'([A-Za-z0-9_]+)=("(?:\\.|[^"\\])*"|\S+)',
            record.getMessage(),
        ):
            try:
                fields[key] = json.loads(value)
            except json.JSONDecodeError:
                continue
        if "event" in fields and (name is None or fields["event"] == name):
            events.append(fields)
    return events


def _prepare_collector(monkeypatch, case: CollectorCase, events: list[str]):
    if case.module is thread_info:
        monkeypatch.setattr(thread_info.util_network, "fetch_thread_network_info", lambda: events.append("collect") or case.payload)
        return lambda output_path=None: thread_info.collect_thread_network_info(output_path)
    if case.module is router_table:
        monkeypatch.setattr(router_table, "fetch_router_table", lambda: events.append("collect") or "raw")
        monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: case.payload)
        return lambda output_path=None: router_table.fetch_and_parse_router_table({}, output_path=output_path)
    if case.module is meshdiag_topology:
        monkeypatch.setattr(meshdiag_topology, "fetch_meshdiag_topology", lambda: events.append("collect") or "raw")
        monkeypatch.setattr(meshdiag_topology, "parse_meshdiag_topology_output", lambda *_args: case.payload)
        monkeypatch.setattr(meshdiag_topology, "enrich_topology_routers", lambda *_args: case.payload)
        return lambda output_path=None: meshdiag_topology.get_meshdiag_topology({}, {}, output_path=output_path)

    monkeypatch.setattr(case.module, "fetch_and_parse_router_table", lambda _map: [])
    monkeypatch.setattr(case.module, "collect_per_router", lambda **_kwargs: events.append("collect") or case.payload)
    return lambda output_path=None: getattr(case.module, case.collector_name)({}, output_path=output_path)


@pytest.mark.parametrize("case", COLLECTOR_CASES, ids=lambda case: case.filename)
def test_cli_collector_saves_normalized_output_before_return(monkeypatch, tmp_path, case):
    events = []
    output_path = tmp_path / case.filename
    collect = _prepare_collector(monkeypatch, case, events)

    def save(payload, path):
        assert payload == case.saved_payload
        assert Path(path) == output_path
        events.append("save")

    monkeypatch.setattr(case.module, "save_json_atomic", save)
    result = collect(output_path)
    events.append("returned")

    assert result is case.payload
    assert events == ["collect", "save", "returned"]


@pytest.mark.parametrize("case", COLLECTOR_CASES, ids=lambda case: case.filename)
def test_cli_collector_without_output_path_does_not_save(monkeypatch, case):
    events = []
    collect = _prepare_collector(monkeypatch, case, events)
    monkeypatch.setattr(case.module, "save_json_atomic", lambda *_args: pytest.fail("unexpected save"))

    assert collect() is case.payload
    assert events == ["collect"]


@pytest.mark.parametrize("case", COLLECTOR_CASES, ids=lambda case: case.filename)
def test_cli_main_delegates_resolved_output_and_maps_collector_failures(monkeypatch, tmp_path, case):
    expected_path = tmp_path / case.filename
    calls = []
    if hasattr(case.module, "os"):
        monkeypatch.setattr(case.module.os.path, "exists", lambda _path: False)
    if case.module is meshdiag_topology:
        monkeypatch.setattr(meshdiag_topology.util_network, "fetch_thread_network_info", lambda: {})
    if case.module in {neighbortable, childtable, childip6}:
        monkeypatch.setattr(case.module, "load_extaddr_map_or_empty", lambda _path: {})

    def collector(*args, **kwargs):
        output_path = args[0] if case.module is thread_info else kwargs["output_path"]
        calls.append(Path(output_path))
        return case.payload

    monkeypatch.setattr(case.module, case.collector_name, collector)
    monkeypatch.setattr(case.module, "save_json_atomic", lambda *_args: pytest.fail("main performed persistence"))

    assert case.module.main(["--datadir", str(tmp_path)]) == 0
    assert calls == [expected_path]

    monkeypatch.setattr(case.module, case.collector_name, lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")))
    assert case.module.main(["--datadir", str(tmp_path)]) == 3


@pytest.mark.parametrize("case", COLLECTOR_CASES[3:], ids=lambda case: case.filename)
def test_per_router_collectors_checkpoint_then_save_final_once(monkeypatch, tmp_path, case):
    events = []
    output_path = tmp_path / case.filename
    monkeypatch.setattr(case.module, "fetch_and_parse_router_table", lambda _map: [])

    def collect_per_router(**kwargs):
        events.append("collect")
        kwargs["on_result"](case.payload, "0x0400", {})
        return case.payload

    monkeypatch.setattr(case.module, "collect_per_router", collect_per_router)
    monkeypatch.setattr(case.module, "_write_checkpoint_best_effort", lambda payload, path: events.append(("checkpoint", payload, Path(path))))
    monkeypatch.setattr(case.module, "save_json_atomic", lambda payload, path: events.append(("final", payload, Path(path))))

    result = getattr(case.module, case.collector_name)({}, output_path=output_path)

    assert result is case.payload
    assert events == [
        "collect",
        ("checkpoint", case.payload, tmp_path / case.filename.replace(".json", ".partial.json")),
        ("final", case.saved_payload, output_path),
    ]


def test_per_router_timeout_only_result_retains_final_and_checkpoint(monkeypatch, tmp_path):
    output_path = tmp_path / OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME
    checkpoint_path = tmp_path / output_path.name.replace(".json", ".partial.json")
    output_path.write_text('[{"id":"old-final"}]', encoding="utf-8")
    checkpoint_path.write_text('[{"id":"old-checkpoint"}]', encoding="utf-8")
    timeout_result = {
        "rloc16": "0x0400",
        "router_child_table": [],
        "_error": {"type": "ResponseTimeout"},
    }
    monkeypatch.setattr(childtable, "fetch_and_parse_router_table", lambda _map: [])
    monkeypatch.setattr(
        childtable, "collect_per_router", lambda **_kwargs: [timeout_result]
    )

    childtable.fetch_all_meshdiag_child_tables({}, output_path=output_path)

    assert output_path.read_text(encoding="utf-8") == '[{"id":"old-final"}]'
    assert checkpoint_path.read_text(encoding="utf-8") == '[{"id":"old-checkpoint"}]'


def _attempted(rloc16, status, ping_status, *, table=None, camel=False):
    if camel:
        return {
            "rloc16": rloc16, "childTable": table or [], "childTableCount": len(table or []),
            "tableAttempt": {"status": status}, "ping": {"status": ping_status},
            "targetIdentity": {"rloc16": rloc16},
        }
    return {
        "rloc16": rloc16, "router_child_table": table or [],
        "table_attempt": {"status": status}, "ping": {"status": ping_status},
        "target_identity": {"rloc16": rloc16},
        **({} if status == "success" else {"_error": {"type": "ResponseTimeout"}}),
    }


@pytest.mark.parametrize("camel", [False, True])
@pytest.mark.parametrize(("status", "ping_status", "table", "expected"), [
    ("success", "not-attempted", None, "answered"),
    ("success", "not-attempted", [{"rloc16": "0x0401"}], "answered"),
    ("timeout", "reply", None, "not-provided"),
    ("error", "reply", None, "not-provided"),
    ("timeout", "no-reply", None, "unanswered"),
    ("timeout", "unavailable", None, "unanswered"),
    ("timeout", "unsupported", None, "unanswered"),
    ("error", "error", None, "unanswered"),
    ("timeout", "not-attempted", None, "unanswered"),
    ("protocol-error", "reply", None, "unanswered"),
    ("timeout", "reply", [{"rloc16": "0x0401"}], "unanswered"),
])
def test_classify_meshdiag_router_table(camel, status, ping_status, table, expected):
    record = _attempted("0x0400", status, ping_status, table=table, camel=camel)
    assert classify_meshdiag_router_table(record) == expected


def test_classify_meshdiag_router_table_requires_identity_and_handles_legacy():
    record = _attempted("0x0400", "timeout", "reply", camel=True)
    record.pop("targetIdentity")
    assert classify_meshdiag_router_table(record) == "unanswered"
    record = _attempted("0x0401", "timeout", "reply", camel=True)
    assert classify_meshdiag_router_table(record) == "unanswered"
    record = _attempted("0x0400", "timeout", "reply", camel=True)
    record["childTableCount"] = 2
    assert classify_meshdiag_router_table(record) == "unanswered"
    assert classify_meshdiag_router_table({"rloc16": "0x0400", "childTable": []}) == "legacy"
    assert classify_meshdiag_router_table(None) == "unanswered"


def test_meshdiag_router_table_summary_guard():
    answered = _attempted("0x0400", "success", "not-attempted")
    missing = _attempted("0x0800", "timeout", "reply")
    summary = meshdiag_router_table_summary([answered, missing])
    assert summary["guardPassed"] is True
    assert summary["notProvided"] == ["0x0800"]
    assert meshdiag_router_table_summary([missing])["guardPassed"] is False


def test_answered_plus_not_provided_outcome_is_complete_and_logged(caplog):
    caplog.set_level("INFO")
    outcome = meshdiag_collection_outcome([
        _attempted("0x0400", "success", "not-attempted"),
        _attempted("0x0800", "timeout", "reply"),
    ])
    assert outcome.status is CollectionStatus.COMPLETE
    assert "count=1 routers=0x0800" in caplog.text
    assert meshdiag_collection_outcome([
        _attempted("0x0400", "success", "not-attempted"),
        _attempted("0x0800", "timeout", "no-reply"),
    ]).status is CollectionStatus.PARTIAL
    assert meshdiag_collection_outcome([]).status is CollectionStatus.COMPLETE


def test_all_not_provided_run_retains_final_and_checkpoint(monkeypatch, tmp_path):
    output_path = tmp_path / OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME
    checkpoint_path = tmp_path / output_path.name.replace(".json", ".partial.json")
    output_path.write_text('[{"id":"old-final"}]', encoding="utf-8")
    checkpoint_path.write_text('[{"id":"old-checkpoint"}]', encoding="utf-8")
    monkeypatch.setattr(childtable, "fetch_and_parse_router_table", lambda _map: [])
    monkeypatch.setattr(childtable, "collect_per_router", lambda **_kwargs: [
        _attempted("0x0400", "timeout", "reply"), _attempted("0x0800", "error", "reply"),
    ])

    childtable.fetch_all_meshdiag_child_tables({}, output_path=output_path)

    assert output_path.read_text(encoding="utf-8") == '[{"id":"old-final"}]'
    assert checkpoint_path.read_text(encoding="utf-8") == '[{"id":"old-checkpoint"}]'


def test_per_router_mixed_result_replaces_final_and_retains_error_record(monkeypatch, tmp_path):
    output_path = tmp_path / OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME
    valid_result = {"rloc16": "0x0400", "router_child_table": []}
    timeout_result = {
        "rloc16": "0x0800",
        "router_child_table": [],
        "_error": {"type": "ResponseTimeout"},
    }
    monkeypatch.setattr(childtable, "fetch_and_parse_router_table", lambda _map: [])
    monkeypatch.setattr(
        childtable,
        "collect_per_router",
        lambda **_kwargs: [valid_result, timeout_result],
    )

    childtable.fetch_all_meshdiag_child_tables({}, output_path=output_path)

    assert json.loads(output_path.read_text(encoding="utf-8")) == [
        {"rloc16": "0x0400", "childTable": []},
        {
            "rloc16": "0x0800",
            "childTable": [],
            "error": {"type": "ResponseTimeout"},
        },
    ]


def _stub_fetch_all_stages(monkeypatch, events):
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_router_table", lambda *_args, **_kwargs: events.append("router-table") or ([], [], {}))
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_meshdiag_topology", lambda *_args, **_kwargs: events.append("meshdiag") or [])
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_ipv6_addresses", lambda *_args: events.append("ipv6") or {})
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_multicast", lambda *_args, **_kwargs: events.append("multicast") or {})
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_detail_routers", lambda *_args: events.append("routers"))
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_expand_children", lambda *_args: events.append("children"))


def test_networkdiag_fetch_all_collector_saves_after_all_stages(monkeypatch, tmp_path):
    events = []
    output_path = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    _stub_fetch_all_stages(monkeypatch, events)
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda _data, path, **_kwargs: events.append(("save", Path(path))),
    )

    result = networkdiag.fetch_network_diag_topology({}, {}, expand_children=True, final_output_path=output_path)
    events.append("returned")

    assert result == {}
    assert events == ["router-table", "meshdiag", "ipv6", "multicast", "routers", "children", ("save", output_path), "returned"]


def test_networkdiag_snapshot_writes_canonical_thread_version_fields(tmp_path):
    output_path = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    record = {
        "extaddr": "0011223344556677",
        "thread_version_decimal": 4,
        "thread_version": "1.3",
        "ver": 4,
        "eui64": "8899aabbccddeeff",
        "isBorderRouter": False,
        "is_border_router": True,
        "br": False,
    }

    networkdiag.save_topology_to_json_file({"0x0400": record}, output_path)

    [saved] = json.loads(output_path.read_text(encoding="utf-8"))
    assert saved["threadVersionDecimal"] == 4
    assert saved["threadVersion"] == "1.3"
    assert saved["eui"] == "8899aabbccddeeff"
    assert "ver" not in saved
    assert "version" not in saved
    assert "eui64" not in saved
    assert saved["isBorderRouter"] is False
    assert "br" not in saved
    assert "is_border_router" not in saved
    assert saved["_merge_conflicts"] == [
        {"path": "isBorderRouter", "current": False, "incoming": True}
    ]


def test_networkdiag_checkpoint_writes_canonical_border_router_field(tmp_path):
    checkpoint_path = tmp_path / "td-otbr-cli-networkdiag-fetch-all.partial.json"
    record = {
        "extaddr": "0011223344556677",
        "isBorderRouter": False,
        "is_border_router": True,
        "br": False,
    }

    networkdiag.save_topology_to_json_file(
        {"0x0400": record}, checkpoint_path, checkpoint=True
    )

    [saved] = json.loads(checkpoint_path.read_text(encoding="utf-8"))
    assert saved["isBorderRouter"] is False
    assert "br" not in saved
    assert "is_border_router" not in saved
    assert saved["_merge_conflicts"] == [
        {"path": "isBorderRouter", "current": False, "incoming": True}
    ]


def test_multicast_network_persists_reed_evidence_in_final_and_checkpoint(
    monkeypatch, tmp_path
):
    record = {
        "extaddr": "0011223344556677",
        "role": "router",
        "type": "child",
        "mode": {"device": "FTD"},
        "isReed": False,
    }
    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_multicast",
        lambda **_kwargs: {"0x0400": record},
    )
    checkpoint = tmp_path / "networkdiag.partial.json"
    final = tmp_path / "networkdiag.json"

    networkdiag.fetch_network_diag_topology_multicast_network(
        checkpoint_filepath=str(checkpoint),
        final_output_path=str(final),
    )

    for path in (checkpoint, final):
        [saved] = json.loads(path.read_text(encoding="utf-8"))
        assert saved["isReed"] is False
        assert saved["_merge_conflicts"] == [
            {"path": "isReed", "current": False, "incoming": True}
        ]


def test_networkdiag_final_and_checkpoint_persist_canonical_response_history(tmp_path):
    history = [{
        "observation_id": "collection:multicast:0:0",
        "collection_id": "collection",
        "capture_sequence": 0,
        "capture_stage": "multicast-network",
        "capture_target": "ff03::1",
        "capture_attempt_index": 0,
        "response_index": 0,
        "response_group_id": "fd00::1|query:1234",
        "responder_ipv6": "fd00::1",
        "query_id": 0x1234,
        "answer_index": 0,
        "final_answer": True,
        "request_association": "query-id",
        "attributed_request_attempt_index": 0,
        "attributed_request": {
            "capture_stage": "multicast-network",
            "capture_target": "ff03::1",
            "attempt_index": 0,
        },
        "requested_type_ids": [0, 1, 2, 8],
        "received_type_ids": [0, 1, 2, 8, 32, 33],
        "malformed_type_ids": [],
        "undecoded_type_ids": [],
        "parse_status": "valid",
    }]
    record = {
        "extaddr": "0011223344556677",
        "tlv_request_values": "0 1 2 8",
        "tlv_response_history": history,
    }
    final_path = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    checkpoint_path = tmp_path / f"{OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME}.partial.json"

    networkdiag.save_topology_to_json_file({"0x0400": record}, final_path)
    networkdiag.save_topology_to_json_file(
        {"0x0400": record}, checkpoint_path, checkpoint=True
    )

    for path in (final_path, checkpoint_path):
        [saved] = json.loads(path.read_text(encoding="utf-8"))
        [observation] = saved["tlvResponseHistory"]
        assert observation["observationId"] == "collection:multicast:0:0"
        assert observation["collectionId"] == "collection"
        assert observation["captureSequence"] == 0
        assert observation["captureAttemptIndex"] == 0
        assert observation["queryId"] == 0x1234
        assert observation["answerIndex"] == 0
        assert observation["finalAnswer"] is True
        assert observation["requestedTypeIds"] == [0, 1, 2, 8]
        assert observation["receivedTypeIds"] == [0, 1, 2, 8, 32, 33]
        assert observation["attributedRequest"]["captureStage"] == "multicast-network"
        assert "tlv_response_history" not in saved
        assert saved["tlvRequestValues"] == "0 1 2 8"
        assert saved["tlvResponseValues"] == "0 1 2 8"
        assert "tlvValues" not in saved
        assert "tlv_values" not in saved


def test_standalone_multicast_persists_per_attempt_response_history(monkeypatch, tmp_path):
    payload = (
        "00080011223344556677"
        "01020400"
        "02010f"
        "0810fd000000000000000000000000000001"
        "18020005"
        "20028000"
        "21021234"
    )
    output = (
        "DIAG_GET.rsp/ans from fd00::1: " + payload + "\n"
        "Ext Address: 0011223344556677\n"
        "Rloc16: 0x0400\n"
        "Mode:\n    RxOnWhenIdle: 1\n    DeviceType: 1\n    NetworkData: 1\n"
        "IP6 Address List:\n    - fd00::1\n"
    )
    monkeypatch.setattr(
        networkdiag.util_ot_ctl,
        "exec_ot_ctl",
        lambda _command: output,
    )
    final_path = tmp_path / "td-otbr-cli-networkdiag-multicast-network.json"
    checkpoint_path = tmp_path / "td-otbr-cli-networkdiag-multicast-network.partial.json"

    networkdiag.fetch_network_diag_topology_multicast_network(
        {},
        {},
        {},
        {},
        checkpoint_filepath=checkpoint_path,
        final_output_path=final_path,
    )

    for path in (final_path, checkpoint_path):
        [saved] = json.loads(path.read_text(encoding="utf-8"))
        assert len(saved["tlvResponseHistory"]) == 4
        assert [entry["captureAttemptIndex"] for entry in saved["tlvResponseHistory"]] == [0, 1, 2, 3]
        assert len({entry["observationId"] for entry in saved["tlvResponseHistory"]}) == 4
        assert all(entry["receivedTypeIds"] == [0, 1, 2, 8, 24, 32, 33] for entry in saved["tlvResponseHistory"])
        assert saved["tlvRequestValues"] == "0 1 2 4 5 6 8 9 16 23 24 25 26 27 28 34"
        assert saved["tlvResponseValues"] == "0 1 2 8 24"
        assert "tlvValues" not in saved


def test_late_multicast_query_id_backfill_reaches_peer_final_and_checkpoint_records(
    monkeypatch, tmp_path
):
    first_output = (
        "DIAG_GET.rsp/ans from fd00::1: "
        "000800112233445566770102040002010f"
        "0810fd000000000000000000000000000001"
        "2002800021021234\n"
        "Ext Address: 0011223344556677\n"
        "Rloc16: 0x0400\n"
        "Mode:\n    RxOnWhenIdle: 1\n    DeviceType: 1\n    NetworkData: 1\n"
        "IP6 Address List:\n    - fd00::1\n"
    )
    late_detailed_output = (
        "DIAG_GET.rsp/ans from fd00::2: "
        "00088899aabbccddeeff0102080002010f"
        "0810fd000000000000000000000000000002"
        "190441636d652002800121021234\n"
        "Ext Address: 8899aabbccddeeff\n"
        "Rloc16: 0x0800\n"
        "Mode:\n    RxOnWhenIdle: 1\n    DeviceType: 1\n    NetworkData: 1\n"
        "IP6 Address List:\n    - fd00::2\n"
        "Vendor Name: Acme\n"
    )
    outputs = iter((first_output, late_detailed_output, "", ""))
    monkeypatch.setattr(networkdiag.util_ot_ctl, "exec_ot_ctl", lambda _command: next(outputs))
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _seconds: None)
    final_path = tmp_path / "td-otbr-cli-networkdiag-multicast-network.json"
    checkpoint_path = tmp_path / "td-otbr-cli-networkdiag-multicast-network.partial.json"

    networkdiag.fetch_network_diag_topology_multicast_network(
        {},
        {},
        {},
        {},
        checkpoint_filepath=checkpoint_path,
        final_output_path=final_path,
    )

    final_records = {
        record["extAddress"]: record
        for record in json.loads(final_path.read_text(encoding="utf-8"))
    }
    checkpoint_records = {
        record["extAddress"]: record
        for record in json.loads(checkpoint_path.read_text(encoding="utf-8"))
    }
    for records in (final_records, checkpoint_records):
        associations = set()
        for extaddr in ("0011223344556677", "8899aabbccddeeff"):
            [observation] = records[extaddr]["tlvResponseHistory"]
            assert observation["queryId"] == 0x1234
            associations.add(observation["requestAssociation"])
            assert observation["attributedRequestAttemptIndex"] == 0
            assert observation["requestedTypeIds"] == [
                int(value) for value in networkdiag.TLV_VALUES_DETAILED.split()
            ]
        assert associations == {"query-id", "request-set"}


@pytest.mark.parametrize(
    ("existing_record", "skip_direct"),
    [
        pytest.param({"tlv_response_history": []}, False, id="empty-snake-case-history"),
        pytest.param({"tlvResponseHistory": []}, False, id="empty-camel-case-history"),
        pytest.param({"tlv_response_history": None}, False, id="null-history"),
        pytest.param(
            {
                "tlv_response_history": [{
                    "parse_status": "valid",
                    "received_type_ids": [0, 1, 2, 8],
                }]
            },
            True,
            id="four-received-application-ids",
        ),
        pytest.param(
            {
                "tlvResponseHistory": [{
                    "parseStatus": "valid",
                    "receivedTypeIds": [0, 1, 2, 32, 33],
                }]
            },
            False,
            id="three-received-application-ids-and-control-tlvs",
        ),
        pytest.param({}, False, id="missing-history"),
        pytest.param(None, False, id="missing-record"),
    ],
)
def test_direct_router_requires_history_field_to_skip_queries(
    monkeypatch, existing_record, skip_direct
):
    rloc16 = "0x0400"
    identity = {"rloc16": rloc16, "extaddr": "0011223344556677"}
    topology_map = {}
    if existing_record is not None:
        topology_map[rloc16] = {**identity, **existing_record}
    calls = []
    delays = []

    def fetch(*args, **kwargs):
        calls.append(args[5])
        return None if len(calls) == 1 else {
            **identity,
            "tlv_response_history": [{"observation_id": "direct-router-response"}],
        }

    monkeypatch.setattr(networkdiag, "fetch_network_diag_for_device", fetch)
    monkeypatch.setattr(networkdiag.time, "sleep", delays.append)
    monkeypatch.setattr(networkdiag, "save_topology_to_json_file", lambda *_args, **_kwargs: None)

    networkdiag.fetch_network_diag_topology_detail_routers(
        [rloc16], topology_map, {}, {}, {}, None, None, {}, None
    )

    assert calls == ([] if skip_direct else [500, 490])
    assert delays == ([] if skip_direct else [0.1])
    assert topology_map[rloc16]["extaddr"] == identity["extaddr"]
    if not skip_direct:
        history = topology_map[rloc16].get(
            "tlv_response_history", topology_map[rloc16].get("tlvResponseHistory")
        )
        assert any(
            observation.get("observation_id") == "direct-router-response"
            for observation in history
        )


def test_exhausted_direct_router_checkpoints_both_no_response_attempts(monkeypatch):
    collection = networkdiag.create_diagnostic_collection_context()
    target = networkdiag.util_network.build_rloc16_ipv6_address(
        networkdiag.util_network.build_rloc_ipv6_address_prefix("fd00::/64"),
        "0400",
    )
    for attempt_index in (0, 1):
        request = networkdiag.register_diagnostic_request(
            collection,
            "direct-router",
            target,
            attempt_index,
            networkdiag.get_tlv_values_for_detail_level(500 if attempt_index == 0 else 490),
            "0x0400",
        )
        networkdiag.build_unframed_tlv_response_observation(
            "Done",
            collection,
            request,
            "direct-router",
            target,
            attempt_index,
        )

    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_for_device",
        lambda *_args, **_kwargs: None,
    )
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _seconds: None)
    checkpoints = []
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda payload, _path, **_kwargs: checkpoints.append(json.loads(json.dumps(payload))),
    )
    topology_map = {}

    networkdiag.fetch_network_diag_topology_detail_routers(
        ["0x0400"],
        topology_map,
        {},
        {},
        {},
        None,
        networkdiag.util_network.build_rloc_ipv6_address_prefix("fd00::/64"),
        {},
        "fetch-all.partial.json",
        collection,
    )

    assert len(checkpoints) == 1
    assert [item["capture_attempt_index"] for item in checkpoints[0]["0x0400"]["tlv_response_history"]] == [0, 1]
    assert all(
        item["parse_status"] == "no-response"
        for item in checkpoints[0]["0x0400"]["tlv_response_history"]
    )


def test_networkdiag_fetch_all_persists_internal_collections_before_return(
    monkeypatch, tmp_path
):
    output_path = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    internal_calls = []

    def router_table(extaddr_map, output_path=None):
        internal_calls.append(("router-table", output_path))
        return []

    def meshdiag(extaddr_map, thread_network_info, output_path=None):
        internal_calls.append(("meshdiag", output_path))
        return []

    def multicast(
        extaddr_map,
        thread_network_info,
        router_table_by_router_id,
        primary_bbr_observation=None,
        checkpoint_filepath=None,
        final_output_path=None,
        collection_context=None,
        attempt_levels=networkdiag.MULTICAST_NETWORK_ATTEMPT_LEVELS,
        on_attempt=None,
    ):
        internal_calls.append(
            ("multicast", checkpoint_filepath, final_output_path, attempt_levels)
        )
        return {}

    monkeypatch.setattr(networkdiag, "fetch_and_parse_router_table", router_table)
    monkeypatch.setattr(networkdiag, "get_meshdiag_topology", meshdiag)
    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_topology_multicast_network",
        multicast,
    )
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_ipv6_addresses", lambda *_args: {})
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_detail_routers", lambda *_args: None)
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_expand_children", lambda *_args: None)
    monkeypatch.setattr(
        networkdiag, "save_topology_to_json_file", lambda *_args, **_kwargs: None
    )

    networkdiag.fetch_network_diag_topology(
        {},
        {},
        td_data_dir=tmp_path,
        checkpoint_filepath=tmp_path / "aggregate.partial.json",
        final_output_path=output_path,
    )

    assert internal_calls == [
        ("router-table", tmp_path / OTBR_CLI_ROUTER_TABLE_FILENAME),
        ("meshdiag", tmp_path / OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME),
        (
            "multicast",
            None,
            tmp_path / OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
            networkdiag.MULTICAST_NETWORK_ATTEMPT_LEVELS,
        ),
    ]


def test_networkdiag_fetch_all_checkpoint_and_final_paths_are_distinct(
    monkeypatch, tmp_path
):
    checkpoint_path = tmp_path / "networkdiag.partial.json"
    final_path = tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    writes = []

    def router_stage(
        _extaddr_map,
        topology,
        _extaddr_to_rloc,
        stage_checkpoint,
        final_output_path=None,
    ):
        networkdiag.save_topology_to_json_file(topology, stage_checkpoint)
        return [], [], {}

    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_topology_router_table",
        router_stage,
    )
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_meshdiag_topology", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_ipv6_addresses", lambda *_args: {})
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_multicast", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_detail_routers", lambda *_args: None)
    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology_expand_children", lambda *_args: None)
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda _payload, path, **_kwargs: writes.append(Path(path)),
    )

    networkdiag.fetch_network_diag_topology(
        {},
        {},
        checkpoint_filepath=checkpoint_path,
        final_output_path=final_path,
    )

    assert writes == [checkpoint_path, final_path]
    assert writes.count(final_path) == 1


@pytest.mark.parametrize(
    ("collector_name", "filename"),
    [
        ("fetch_network_diag_topology_multicast_network", OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME),
        ("fetch_network_diag_topology_multicast_neighbors", OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME),
    ],
)
def test_networkdiag_multicast_collector_checkpoint_final_and_return_order(monkeypatch, tmp_path, collector_name, filename):
    events = []
    payload = {"0x0400": {"extaddr": "0011223344556677"}}
    checkpoint_path = tmp_path / filename.replace(".json", ".partial.json")
    output_path = tmp_path / filename
    monkeypatch.setattr(networkdiag, "fetch_network_diag_multicast", lambda **_kwargs: events.append("collect") or payload)
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda _data, path, **_kwargs: events.append(Path(path)),
    )

    result = getattr(networkdiag, collector_name)(checkpoint_filepath=str(checkpoint_path), final_output_path=str(output_path))
    events.append("returned")

    assert result is payload
    assert events == ["collect", checkpoint_path, output_path, "returned"]


def test_multicast_neighbors_prefix_failure_reports_preflight_and_keeps_final(
    monkeypatch, tmp_path, caplog
):
    output = tmp_path / OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME
    output.write_text('[{"previous": true}]\n')
    calls = []
    monkeypatch.setattr(
        networkdiag.util_ot_ctl, "exec_ot_ctl",
        lambda command: calls.append(command) or "Done",
    )
    monkeypatch.setattr(
        networkdiag, "fetch_and_parse_router_table",
        lambda *_a, **_kw: pytest.fail("router collection must not start"),
    )
    caplog.set_level(logging.INFO)

    with pytest.raises(networkdiag.util_network.PrefixFetchError):
        networkdiag.main_multicast_neighbors(["--datadir", str(tmp_path)])

    assert calls == ["prefix meshlocal"]
    assert output.read_text() == '[{"previous": true}]\n'
    assert not list(tmp_path.glob("*.partial.json"))
    operation, = _structured_events(caplog, "operation_end")
    assert operation["output_state"] == "completion_only"
    started, = _structured_events(caplog, "step_start")
    ended, = _structured_events(caplog, "step_end")
    assert started["step"] == ended["step"] == "thread-network-info"
    assert ended["state"] == "raised"
    assert ended["error_type"] == "PrefixFetchError"
    assert ended["reason_code"] == "invalid-prefix-output"
    assert ended["elapsed_s"] >= 0
    assert not _structured_events(caplog, "write")


@pytest.mark.parametrize("multicast_addr", ["ff03::1", "ff02::1"])
def test_multicast_networkdiag_request_metadata_matches_commands(monkeypatch, multicast_addr):
    commands = []
    delays = []
    parsed_requests = []
    collection = networkdiag.create_diagnostic_collection_context()
    expected_tlv_sets = [
        networkdiag.TLV_VALUES_DETAILED,
        "0 1 2 8",
        "0 1 2 28",
        "0 1 2",
    ]
    expected_type_ids = [
        [int(value) for value in tlv_values.split()]
        for tlv_values in expected_tlv_sets
    ]

    def parse_output(_output, _extaddr_map, **kwargs):
        request = kwargs["request_context"]
        attempt_index = kwargs["capture_attempt_index"]
        assert kwargs["collection_context"] is collection
        assert kwargs["capture_target"] == multicast_addr
        assert request["capture_target"] == multicast_addr
        assert request["attempt_index"] == attempt_index
        assert [
            item["requested_type_ids"] for item in collection["request_attempts"]
        ] == expected_type_ids
        parsed_requests.append(request["requested_type_ids"])
        return {}

    monkeypatch.setattr(
        networkdiag.util_ot_ctl,
        "exec_ot_ctl",
        lambda command: commands.append(command) or "",
    )
    monkeypatch.setattr(
        networkdiag,
        "parse_multicast_diag_output",
        parse_output,
    )
    monkeypatch.setattr(networkdiag.time, "sleep", delays.append)

    result = networkdiag.fetch_network_diag_multicast(
        multicast_addr,
        extaddr_map={},
        thread_network_info={},
        router_table_by_router_id={},
        primary_bbr_observation=None,
        collection_context=collection,
    )

    assert result == {}
    assert commands == [
        f"networkdiagnostic get {multicast_addr} {tlv_values}"
        for tlv_values in expected_tlv_sets
    ]
    assert parsed_requests == expected_type_ids
    assert delays == [0.1, 0.1, 0.1]


def test_multicast_basic_retry_retains_detailed_thread_version(monkeypatch):
    detailed = (Path(__file__).parent / "logs" / "test_tlvs_7c00.txt").read_text(encoding="utf-8")
    basic = (
        "DIAG_GET.rsp/ans from fd00::1: 00088e3b369df65e949601027c00\n"
        "Ext Address: 8e3b369df65e9496\nRloc16: 0x7c00\n"
    )
    responses = iter((detailed, basic, basic, basic))
    monkeypatch.setattr(networkdiag.util_ot_ctl, "exec_ot_ctl", lambda _command: next(responses))
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _delay: None)

    result = networkdiag.fetch_network_diag_multicast("ff03::1")

    assert result["0x7c00"]["thread_version_decimal"] == 4
    assert result["0x7c00"]["thread_version"] == "1.3"


@pytest.mark.parametrize(
    "collector_name",
    [
        "fetch_network_diag_topology_multicast_network",
        "fetch_network_diag_topology_multicast_neighbors",
    ],
)
def test_networkdiag_multicast_collectors_observe_primary_bbr_by_default(
    monkeypatch, collector_name
):
    captured = {}
    monkeypatch.setattr(
        networkdiag,
        "collect_primary_bbr_observation",
        lambda: {"primary": {"server16": "0x8c00"}},
    )
    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_multicast",
        lambda **kwargs: captured.update(kwargs) or {},
    )

    assert getattr(networkdiag, collector_name)() == {}
    assert captured["primary_bbr_observation"] == {"primary": {"server16": "0x8c00"}}


def test_networkdiag_collectors_without_paths_do_not_write_standalone_files(monkeypatch):
    events = []
    _stub_fetch_all_stages(monkeypatch, events)
    monkeypatch.setattr(networkdiag, "fetch_network_diag_multicast", lambda **_kwargs: {})
    monkeypatch.setattr(networkdiag, "save_topology_to_json_file", lambda *_args: pytest.fail("unexpected save"))

    assert networkdiag.fetch_network_diag_topology({}, {}) == {}
    assert networkdiag.fetch_network_diag_topology_multicast_network() == {}
    assert networkdiag.fetch_network_diag_topology_multicast_neighbors() == {}


def test_networkdiag_checkpoint_serializer_treats_none_as_no_output(monkeypatch):
    monkeypatch.setattr(
        networkdiag,
        "save_json_atomic",
        lambda *_args: pytest.fail("unexpected save"),
    )

    assert networkdiag.save_topology_to_json_file({}, None) is None


def test_networkdiag_checkpoint_failure_propagates_from_aggregate_stage(monkeypatch):
    router = {
        "router_id": 1,
        "rloc16": "0x0400",
        "extaddr": "0011223344556677",
    }
    monkeypatch.setattr(
        networkdiag,
        "fetch_and_parse_router_table",
        lambda _extaddr_map, output_path=None: [router],
    )
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            OSError("checkpoint disk full")
        ),
    )

    with pytest.raises(OSError, match="checkpoint disk full"):
        networkdiag.fetch_network_diag_topology_router_table(
            {},
            {},
            {},
            "/tmp/networkdiag.partial.json",
        )


def test_networkdiag_fetch_all_main_delegates_both_output_paths(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(networkdiag.os.path, "exists", lambda _path: False)
    monkeypatch.setattr(networkdiag.util_network, "fetch_thread_network_info", lambda: {})
    monkeypatch.setattr(networkdiag, "print_network_diag_topology", lambda _data: None)

    def collect(*_args, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(networkdiag, "fetch_network_diag_topology", collect)
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda *_args: pytest.fail("main performed persistence"),
    )

    assert networkdiag.main_fetch_all(["--datadir", str(tmp_path)]) == 0
    assert Path(captured["checkpoint_filepath"]) == (
        tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME.replace(".json", ".partial.json")
    )
    assert Path(captured["final_output_path"]) == (
        tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    )
    assert captured["children_ping_fallback"] is False

    monkeypatch.setattr(
        networkdiag,
        "fetch_network_diag_topology",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert networkdiag.main_fetch_all(["--datadir", str(tmp_path)]) == 3


@pytest.mark.parametrize(
    ("main_fn", "collector_name", "filename"),
    [
        (
            networkdiag.main_multicast_network,
            "fetch_network_diag_topology_multicast_network",
            OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
        ),
        (
            networkdiag.main_multicast_neighbors,
            "fetch_network_diag_topology_multicast_neighbors",
            OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME,
        ),
    ],
)
def test_networkdiag_multicast_main_delegates_both_output_paths(
    monkeypatch, tmp_path, main_fn, collector_name, filename
):
    captured = {}
    monkeypatch.setattr(networkdiag.os.path, "exists", lambda _path: False)
    monkeypatch.setattr(networkdiag.util_network, "fetch_thread_network_info", lambda: {})
    monkeypatch.setattr(networkdiag, "fetch_and_parse_router_table", lambda _map: [])
    monkeypatch.setattr(networkdiag, "print_network_diag_topology", lambda _data: None)

    def collect(*_args, **kwargs):
        captured.update(kwargs)
        return {}

    monkeypatch.setattr(networkdiag, collector_name, collect)
    monkeypatch.setattr(
        networkdiag,
        "save_topology_to_json_file",
        lambda *_args: pytest.fail("main performed persistence"),
    )

    assert main_fn(["--datadir", str(tmp_path)]) == 0
    assert Path(captured["checkpoint_filepath"]) == (
        tmp_path / filename.replace(".json", ".partial.json")
    )
    assert Path(captured["final_output_path"]) == tmp_path / filename

    monkeypatch.setattr(
        networkdiag,
        collector_name,
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(OSError, match="disk full"):
        main_fn(["--datadir", str(tmp_path)])


def test_cli_mains_no_longer_contain_final_save_calls():
    mains = [
        thread_info.main,
        router_table.main,
        meshdiag_topology.main,
        neighbortable.main,
        childtable.main,
        childip6.main,
        networkdiag.main_fetch_all,
        networkdiag.main_multicast_network,
        networkdiag.main_multicast_neighbors,
    ]
    for main_fn in mains:
        source = inspect.getsource(main_fn)
        assert "save_json_atomic(" not in source
        assert "save_topology_to_json_file(" not in source


@pytest.mark.parametrize(
    "records",
    [[{"router_id": "0x01"}], []],
    ids=["records", "empty"],
)
def test_router_table_bulk_summary_counts_records_and_preserves_return(
    monkeypatch, tmp_path, caplog, records
):
    caplog.set_level(logging.INFO)
    clock = iter((12.0, 12.25))
    monkeypatch.setattr(router_table.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(router_table, "fetch_router_table", lambda: "raw")
    monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: records)
    monkeypatch.setattr(router_table, "save_final_json", lambda *_args, **_kwargs: True)
    output = tmp_path / "nested" / "router-table.json"

    result = router_table.fetch_and_parse_router_table({}, output_path=output)

    assert result is records
    summaries = _structured_events(caplog, "collector_summary")
    assert len(summaries) == 1
    assert summaries[0]["command"] == "router-table"
    assert summaries[0]["stage"] == "bulk"
    assert summaries[0]["router_records"] == len(records)
    assert summaries[0]["collection_elapsed_ms"] == 250
    assert summaries[0]["final"] == "saved"


def test_router_table_empty_raw_output_logs_one_failed_summary(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    clock = iter((1.0, 1.1))
    monkeypatch.setattr(router_table.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(router_table, "fetch_router_table", lambda: "")

    with pytest.raises(ValueError, match="output is empty"):
        router_table.fetch_and_parse_router_table()

    summary, = _structured_events(caplog, "collector_summary")
    assert summary["state"] == "failed"
    assert summary["router_records"] is None
    assert summary["final"] == "not_requested"


def test_router_table_without_output_reports_collection_without_write(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    records = [{"router_id": "0x01"}]
    monkeypatch.setattr(router_table, "fetch_router_table", lambda: "raw")
    monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: records)
    monkeypatch.setattr(
        router_table,
        "save_final_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected save"),
    )

    assert router_table.fetch_and_parse_router_table() is records

    summary, = _structured_events(caplog, "collector_summary")
    assert summary["router_records"] == 1
    assert summary["final"] == "not_requested"
    assert not _structured_events(caplog, "write")


def test_router_table_writer_false_is_retained_and_conversion_failure_is_summarized(
    monkeypatch, caplog, tmp_path
):
    caplog.set_level(logging.INFO)
    records = [{"router_id": "0x01"}]
    monkeypatch.setattr(router_table, "fetch_router_table", lambda: "raw")
    monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: records)
    monkeypatch.setattr(router_table, "save_final_json", lambda *_args, **_kwargs: False)

    assert router_table.fetch_and_parse_router_table(
        {}, output_path=tmp_path / "nested" / "router.json"
    ) is records
    summary, = _structured_events(caplog, "collector_summary")
    write, = _structured_events(caplog, "write")
    assert summary["final"] == "retained_previous"
    assert write["disposition"] == "retained_previous"
    assert not any("Saved router table" in record.getMessage() for record in caplog.records)

    caplog.clear()
    monkeypatch.setattr(
        router_table,
        "convert_keys_to_camel_case",
        lambda *_args: (_ for _ in ()).throw(ValueError("conversion failed")),
    )
    with pytest.raises(ValueError, match="conversion failed"):
        router_table.fetch_and_parse_router_table({}, output_path=tmp_path / "router.json")
    summary, = _structured_events(caplog, "collector_summary")
    assert summary["state"] == "failed"
    assert summary["router_records"] == 1
    assert summary["final"] == "not_attempted"
    assert not _structured_events(caplog, "write")


def test_router_table_writer_exception_is_logged(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(router_table, "fetch_router_table", lambda: "raw")
    monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: [])
    monkeypatch.setattr(
        router_table,
        "save_final_json",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(TypeError("serialization failed")),
    )
    with pytest.raises(TypeError, match="serialization failed"):
        router_table.fetch_and_parse_router_table({}, output_path=tmp_path / "one.json")
    write, = _structured_events(caplog, "write")
    assert write["disposition"] == "failed"
    assert write["error_type"] == "TypeError"


def test_meshdiag_bulk_summary_reports_child_entries_and_false_write(
    monkeypatch, caplog, tmp_path
):
    caplog.set_level(logging.INFO)
    clock = iter((3.0, 3.125))
    monkeypatch.setattr(meshdiag_topology.time, "monotonic", lambda: next(clock))
    records = [{"router_id": "0x01", "total_children": 2}, {"total_children": 1}]
    monkeypatch.setattr(meshdiag_topology, "fetch_meshdiag_topology", lambda: "raw")
    monkeypatch.setattr(meshdiag_topology, "parse_meshdiag_topology_output", lambda *_args: records)
    monkeypatch.setattr(meshdiag_topology, "enrich_topology_routers", lambda *_args: records)
    monkeypatch.setattr(meshdiag_topology, "save_final_json", lambda *_args, **_kwargs: False)

    result = meshdiag_topology.get_meshdiag_topology({}, {}, tmp_path / "nested" / "topology.json")

    assert result is records
    summary, = _structured_events(caplog, "collector_summary")
    write, = _structured_events(caplog, "write")
    assert summary["command"] == "meshdiag topology"
    assert summary["stage"] == "bulk"
    assert summary["router_records"] == 2
    assert summary["child_entries"] == 3
    assert summary["collection_elapsed_ms"] == 125
    assert summary["final"] == "retained_previous"
    assert write["disposition"] == "retained_previous"
    assert any("Converted 2 entries" in record.getMessage() for record in caplog.records)
    assert not any("Saved 2 entries after converting" in record.getMessage() for record in caplog.records)


def test_meshdiag_conversion_failure_reports_collection_but_no_write(
    monkeypatch, caplog, tmp_path
):
    caplog.set_level(logging.INFO)
    records = [{"total_children": 2}]
    monkeypatch.setattr(meshdiag_topology, "fetch_meshdiag_topology", lambda: "raw")
    monkeypatch.setattr(meshdiag_topology, "parse_meshdiag_topology_output", lambda *_args: records)
    monkeypatch.setattr(meshdiag_topology, "enrich_topology_routers", lambda *_args: records)
    monkeypatch.setattr(
        meshdiag_topology,
        "convert_keys_to_camel_case",
        lambda *_args: (_ for _ in ()).throw(ValueError("conversion failed")),
    )
    monkeypatch.setattr(
        meshdiag_topology,
        "save_final_json",
        lambda *_args, **_kwargs: pytest.fail("write after conversion failure"),
    )

    with pytest.raises(ValueError, match="conversion failed"):
        meshdiag_topology.get_meshdiag_topology(
            {}, {}, tmp_path / "nested" / "topology.json"
        )

    summary, = _structured_events(caplog, "collector_summary")
    assert summary["state"] == "failed"
    assert summary["router_records"] == 1
    assert summary["child_entries"] == 2
    assert summary["final"] == "not_attempted"
    assert not _structured_events(caplog, "write")


@pytest.mark.parametrize(
    ("module", "invoke", "prepare"),
    [
        (
            router_table,
            lambda output: router_table.fetch_and_parse_router_table({}, output_path=output),
            lambda monkeypatch: (
                monkeypatch.setattr(router_table, "fetch_router_table", lambda: "raw"),
                monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: []),
            ),
        ),
        (
            meshdiag_topology,
            lambda output: meshdiag_topology.get_meshdiag_topology({}, {}, output_path=output),
            lambda monkeypatch: (
                monkeypatch.setattr(meshdiag_topology, "fetch_meshdiag_topology", lambda: "raw"),
                monkeypatch.setattr(meshdiag_topology, "parse_meshdiag_topology_output", lambda *_args: []),
                monkeypatch.setattr(meshdiag_topology, "enrich_topology_routers", lambda *_args: []),
            ),
        ),
    ],
    ids=["router-table", "meshdiag-topology"],
)
def test_bulk_companion_write_failure_is_reported_without_swallowing(
    monkeypatch, caplog, tmp_path, module, invoke, prepare
):
    caplog.set_level(logging.INFO)
    prepare(monkeypatch)
    monkeypatch.setattr(
        util_data,
        "write_network_scope",
        lambda *_args: (_ for _ in ()).throw(OSError("companion failed")),
    )
    output = tmp_path / "nested" / "td-otbr-cli-snapshot.json"
    output.parent.mkdir()

    with pytest.raises(OSError, match="companion failed"):
        invoke(output)

    write, = _structured_events(caplog, "write")
    summary, = _structured_events(caplog, "collector_summary")
    assert write["disposition"] == "failed"
    assert write["error_type"] == "OSError"
    assert summary["final"] == "failed"
    assert output.exists()


@pytest.mark.parametrize(
    ("payload", "expected_fields"),
    [({"network_name": "secret-value"}, 1), ({}, 0)],
    ids=["normal", "empty"],
)
def test_thread_network_info_logs_fields_only_and_preserves_ext_pan_id(
    monkeypatch, caplog, tmp_path, payload, expected_fields
):
    caplog.set_level(logging.INFO)
    clock = iter((7.0, 7.5))
    monkeypatch.setattr(thread_info.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(thread_info.util_network, "fetch_thread_network_info", lambda: payload)
    writes = []
    monkeypatch.setattr(
        thread_info,
        "save_final_json",
        lambda *args, **kwargs: writes.append((args, kwargs)) or True,
    )
    output = tmp_path / "nested" / "metadata.json"

    result = thread_info.collect_thread_network_info(output, ext_pan_id="0x1234")

    assert result is payload
    assert writes[0][0][1] == output
    assert writes[0][1]["ext_pan_id"] == "0x1234"
    summary, = _structured_events(caplog, "collector_summary")
    assert summary["command"] == "thread-network-info"
    assert summary["stage"] == "metadata"
    assert summary["fields"] == expected_fields
    assert summary["elapsed_ms"] == 500
    assert "secret-value" not in caplog.text


def test_thread_network_info_without_output_reports_not_requested(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    clock = iter((4.0, 4.1))
    payload = {"network_name": "not-logged"}
    monkeypatch.setattr(thread_info.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(thread_info.util_network, "fetch_thread_network_info", lambda: payload)
    monkeypatch.setattr(
        thread_info,
        "save_final_json",
        lambda *_args, **_kwargs: pytest.fail("unexpected save"),
    )

    assert thread_info.collect_thread_network_info() is payload

    summary, = _structured_events(caplog, "collector_summary")
    assert summary["fields"] == 1
    assert summary["final"] == "not_requested"
    assert "not-logged" not in caplog.text


@pytest.mark.parametrize("existing", [False, True])
@pytest.mark.parametrize("response", [
    "Error: command timed out after 30s", "error 7: NotFound", "", "Done",
    "unknown payload", "Unknown: value", None,
])
def test_thread_network_info_rejects_failed_dataset_without_publication(
    monkeypatch, tmp_path, caplog, existing, response
):
    output = tmp_path / OTBR_CLI_THREAD_NETWORK_INFO_FILENAME
    sidecar = util_data.network_scope_path(output)
    if existing:
        output.write_bytes(b'{"networkName":"previous"}')
        sidecar.write_bytes(b'{"previous":"scope"}')
    replies = iter(["fd00:1:2:3::/64\nDone", "fd00:4:5:6::/64\nDone", response])
    monkeypatch.setattr(thread_info.util_network.util_ot_ctl, "exec_ot_ctl", lambda _: next(replies))
    monkeypatch.setattr(thread_info, "save_final_json", lambda *a, **k: pytest.fail("unexpected publication"))
    assert thread_info.main(["--datadir", str(tmp_path)]) == 5
    if existing:
        assert output.read_bytes() == b'{"networkName":"previous"}'
        assert sidecar.read_bytes() == b'{"previous":"scope"}'
    else:
        assert not output.exists()
        assert not sidecar.exists()


def test_meshdiag_topology_enrichment_uses_full_cidr(monkeypatch):
    address = "fda5:494c:9a12::1234"
    monkeypatch.setattr(meshdiag_topology.util_network, "fetch_omr_prefix", lambda: pytest.fail("unexpected query"))
    rows = meshdiag_topology.enrich_topology_routers(
        [{"id": "01", "ipv6_addrs": [address]}],
        {"prefix_omr": "fda5:494c:9a12:0::/64", "prefix_omr_ipv6addr_prefix": "fda5:494c:9a12:0"},
    )
    assert rows[0]["omr_ipv6_addr"] == address


def test_multicast_enrichment_passes_full_cidr_through_existing_queries(monkeypatch):
    address = "fda5:494c:9a12::1234"
    calls = []
    monkeypatch.setattr(networkdiag.util_ot_ctl, "exec_ot_ctl", lambda command: calls.append(command) or "Done")
    monkeypatch.setattr(networkdiag.time, "sleep", lambda _: None)
    monkeypatch.setattr(networkdiag, "parse_multicast_diag_output", lambda *a, **k: {
        "0x0400": {"extaddr": "0011223344556677", "rloc16": "0x0400", "ipv6_addrs": [address]},
    })
    result = networkdiag.fetch_network_diag_multicast(
        "ff03::1", thread_network_info={"prefix_omr": "fda5:494c:9a12:0::/64"},
    )
    assert result["0x0400"]["omr_ipv6_addr"] == address
    assert len(calls) == 4
    assert all(command.startswith("networkdiagnostic get ") for command in calls)


def test_meshdiag_empty_parsed_output_keeps_empty_result_policy(monkeypatch, caplog, tmp_path):
    caplog.set_level(logging.INFO)
    records = []
    monkeypatch.setattr(meshdiag_topology, "fetch_meshdiag_topology", lambda: "raw")
    monkeypatch.setattr(meshdiag_topology, "parse_meshdiag_topology_output", lambda *_args: records)
    monkeypatch.setattr(meshdiag_topology, "enrich_topology_routers", lambda *_args: records)
    writes = []
    monkeypatch.setattr(
        meshdiag_topology,
        "save_final_json",
        lambda payload, path, *_args, **_kwargs: writes.append((payload, path)) or True,
    )

    result = meshdiag_topology.get_meshdiag_topology({}, {}, tmp_path / "empty.json")

    assert result is records
    assert writes == [(records, tmp_path / "empty.json")]
    summary, = _structured_events(caplog, "collector_summary")
    assert summary["router_records"] == 0
    assert summary["child_entries"] == 0
    assert summary["final"] == "saved"


def test_bbr_nested_router_table_emits_separate_summaries_and_one_request(
    monkeypatch, caplog
):
    caplog.set_level(logging.INFO)
    requests = []
    records = [{"router_id": "0x01"}]
    monkeypatch.setattr(
        router_table, "fetch_router_table", lambda: requests.append("router table") or "raw"
    )
    monkeypatch.setattr(router_table, "parse_router_table", lambda *_args: records)
    monkeypatch.setattr(bbr.util_ot_ctl, "exec_ot_ctl", lambda command: "Done")

    result = bbr.collect_primary_bbr()

    assert requests == ["router table"]
    assert list(result) == ["bbr", "routers"]
    events = _structured_events(caplog, "collector_summary")
    assert [event["command"] for event in events] == ["router-table", "bbr"]
    assert events[0]["router_records"] == 1
    assert events[1]["router_records"] == 1
    assert events[1]["primary_bbr_present"] is False