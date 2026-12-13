from __future__ import annotations

import hashlib
import json
import logging
import os
from io import BytesIO
from urllib.error import HTTPError, URLError
from uuid import UUID

import pytest

import otbr_restapi_cli as cli
import otbr_restapi_diagnostics as dispatcher
import otbr_restapi_util as rest
import td_cli
from td_const import OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
from td_logging import CLI_LOG_NAME
from td_device_fields import normalize_input_record
from td_unified_dataset import _extract


ACTION_TYPE = "getNetworkDiagnosticTask"
FF33 = "ff33:40:fdde:ad00:beef:0:0:1"
PREFIX = "fdde:ad00:beef:0::/64"
EXT1, EXT2, EXT3 = "1234567890abcde1", "1234567890abcde2", "1234567890abcde3"
EUI = "abcdefab01234567"
PREVIOUS = b'{ "previous": true }\n'
ABSENT = object()
NETWORK_KEY = "52ed42fa4e3b13464b1669f47720ab8d"
PSKC = "7daebce6c807283e99a7c1305a8bf89c"


def dataset(prefix=PREFIX, **fields):
    return {
        "meshLocalPrefix": prefix, "networkKey": NETWORK_KEY, "pskc": PSKC,
        "extPanId": "1234567890abcdef",
        "activeTimestamp": {"seconds": 1, "ticks": 2, "authoritative": False, "other": NETWORK_KEY},
        **fields,
    }


def dataset_error():
    return HTTPError(
        "http://example.test/node/dataset/active", 503, PSKC,
        {"Content-Type": "application/json"},
        BytesIO(json.dumps(dataset(message=f"unknown field {NETWORK_KEY}")).encode()),
    )


def uid(number):
    return str(UUID(int=number))


def ref(number, resource_type="diagnostics"):
    return {"type": resource_type, "id": uid(number)}


def action(number=101, *, ids=ABSENT, status="completed", resource_type=ACTION_TYPE):
    result = {"id": uid(number), "type": resource_type, "attributes": {"status": status}}
    if ids is not ABSENT:
        result["relationships"] = {"result": {"data": ids}}
    return result


def diagnostic(number, ext=EXT1, rloc="0x1000", **fields):
    return {"data": {
        "id": uid(number), "type": "networkDiagnostics",
        "attributes": {"extAddress": ext, "rloc16": rloc, **fields},
    }}


def level(number, refs, *responses):
    return [
        {"data": []}, {"data": [action(number, status="pending")]},
        {"data": action(number, ids=refs)}, *responses,
    ]


def ladder():
    return (
        level(101, [ref(1)], diagnostic(1, eui=EUI))
        + level(102, [ref(2), ref(3)], diagnostic(2, rloc=4096,
                                                ipv6Addresses=["fd00::1"]),
                diagnostic(3, EXT2, "0x1001"))
        + level(103, [ref(4)], diagnostic(4, EXT3, "0x1002"))
    )


class JsonResponse(BytesIO):
    status = 200
    headers = {"Content-Type": "application/vnd.api+json"}


@pytest.fixture
def wire(monkeypatch):
    def install(*responses, clock=None):
        calls = []
        queued = iter(responses)

        def urlopen(request, *, timeout):
            calls.append((request.method, request.selector, request.data, timeout))
            response = next(queued)
            if callable(response):
                response = response()
            if isinstance(response, int):
                raise HTTPError(request.full_url, response, "test error", {}, None)
            if isinstance(response, (HTTPError, URLError)):
                raise response
            return JsonResponse(b"" if response is None else json.dumps(response).encode())

        monkeypatch.setattr(rest, "urlopen", urlopen)
        monkeypatch.setattr(rest, "_open_same_endpoint", urlopen)
        if clock is not None:
            monkeypatch.setattr(rest.time, "monotonic", lambda: clock[0])
            monkeypatch.setattr(rest.time, "sleep", lambda delay: clock.__setitem__(0, clock[0] + delay))
        return calls

    return install


@pytest.mark.parametrize(("refs", "expected"), [
    ([ref(1), ref(2), ref(3)], ("many", (uid(1), uid(2), uid(3)))),
    ([], ("many", ())),
    (ref(1), ("one", (uid(1),))),
    (ABSENT, ("absent", ())),
    ([ref(1), ref(1)], None),
    ([{"type": "diagnostics", "id": "not-a-uuid"}], None),
    ([ref(1, "networkDiagnostics")], None),
])
def test_result_relationship_contract_fixture(refs, expected):
    document = {"data": action(ids=refs)}
    assert rest.extract_action_result_id(document) == (uid(1) if isinstance(refs, dict) else None)
    if expected is None:
        with pytest.raises(rest.OTBRInvalidResponseError):
            rest.extract_action_result_ids(document)
    else:
        actual = rest.extract_action_result_ids(document)
        assert (actual.kind, actual.ids) == expected


@pytest.fixture
def mixed_results():
    wrong_type = diagnostic(7)
    wrong_type["data"]["type"] = "energyScanReport"
    return level(
        101, [ref(n) for n in range(1, 9)],
        diagnostic(1, eui=EUI),
        diagnostic(2, EXT1.upper(), "0x1001"),
        diagnostic(3, EXT2, 4096, eui="invalid"),
        diagnostic(4, "0" * 16),
        404,
        diagnostic(9),
        wrong_type,
        diagnostic(8, EXT3, "0xffff"),
    )


@pytest.mark.parametrize("group", ["ff02::1", "ff03::1", FF33, "ff32:40:fd00::1"])
def test_tmf_accepts_link_and_realm_local_groups(group):
    assert rest.validate_tmf_multicast_group(group) == group


@pytest.mark.parametrize("group", [
    "ff01::1", "ff04::1", "ff05::1", "ff83::1", "ff43::1", "ff23::1",
    "ff33:140:fd00::1", "ff33:41:fd00::1", "ff33:40:fd00::", "ff03::", "ff03::1%eth0",
    "fd00::1",
])
def test_tmf_rejects_invalid_groups(group):
    with pytest.raises(rest.OTBRUsageError):
        rest.validate_tmf_multicast_group(group)


def test_ipv6_destination_attributes_do_not_change_unicast_formats(wire):
    calls = wire(*({"data": []} for _ in range(4)))
    client = rest.OTBRRestApiClient()
    destinations = [("fd00::1", "ipv6"), (EXT1, "extended"), (EXT2, "mleid"), ("001000", "rloc")]
    for destination, destination_type in destinations:
        client.enqueue_get_network_diagnostic_task(
            destination=destination, destination_type=destination_type, types=[1],
        )
    assert [json.loads(body)["data"][0]["attributes"] for _, _, body, _ in calls] == [
        {"destination": address, "destinationType": kind, "types": ["rloc16"]}
        for address, kind in destinations
    ]
    with pytest.raises(rest.OTBRUsageError):
        client.enqueue_get_network_diagnostic_task(
            destination="fe80::1%eth0", destination_type="ipv6", types=[1],
        )
    with pytest.raises(rest.OTBRUsageError, match="Mesh diagnostic"):
        client.fetch_multicast_diagnostics_ladder("ff03::1", levels=[("a", [1]), ("b", [29])])
    assert len(calls) == 4


def test_recommended_tlvs_are_constructed_for_multicast(wire):
    calls = wire(*level(101, [ref(1)], diagnostic(1)))
    result = rest.OTBRRestApiClient().fetch_multicast_diagnostics(
        "ff03::1", types=rest.RECOMMENDED_DIAGNOSTIC_TLVS,
    )

    assert result.outcome == "completed"
    post = next(call for call in calls if call[0] == "POST")
    attributes = json.loads(post[2])["data"][0]["attributes"]
    assert {key: attributes[key] for key in ("destination", "destinationType", "types")} == {
        "destination": "ff03::1",
        "destinationType": "ipv6",
        "types": rest.RECOMMENDED_DIAGNOSTIC_TLVS,
    }
    assert attributes["timeout"] == 15


def test_additive_collection_provenance_survives_unified_extraction():
    provenance = {
        "stages": ["A", "D"],
        "actionIds": {"A": uid(101), "D": uid(102)},
        "diagnosticIds": {"A": uid(1), "D": uid(2)},
    }
    payload = {"data": [{
        "id": uid(1),
        "type": "networkDiagnostics",
        "attributes": {"extAddress": EXT1, "rloc16": "0x1000", "collection": provenance},
    }]}

    rows = _extract({
        "file": OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
        "extractor": "json-api",
    }, payload)
    normalized = normalize_input_record(rows[0], source="otbr-restapi")

    assert rows[0]["collection"] == provenance
    assert normalized["collection"] == provenance


@pytest.mark.parametrize(("refs", "expected"), [
    ([], "completed-empty"),
    ([ref(1)], "results-unavailable"),
    (ref(1), "unexpected-result-shape"),
    (ABSENT, "unexpected-result-shape"),
    ([ref(1), ref(1)], "unexpected-result-shape"),
])
def test_completion_shape_decides_result_path(wire, refs, expected):
    calls = wire(*level(101, refs, 404))
    result = rest.OTBRRestApiClient().fetch_multicast_diagnostics("ff03::1", types=[0, 1])
    assert result.outcome == expected
    assert result.action_id == uid(101)
    assert len(calls) == (4 if expected == "results-unavailable" else 3)


def test_retrieval_validates_items_and_keeps_nonambiguous_fields(wire, mixed_results):
    calls = wire(*mixed_results)
    result = rest.OTBRRestApiClient().fetch_multicast_diagnostics(FF33, types=[0, 1, 23])
    assert result.outcome == "partial"
    assert [call[1] for call in calls[3:]] == [f"/api/diagnostics/{uid(i)}" for i in range(1, 9)]
    assert result.result_ids == tuple(uid(i) for i in range(1, 9))
    assert [(item["extAddress"], item.get("eui"), item["rloc16Form"]) for item in result.items] == [
        (EXT1, EUI, "router-form"), (EXT2, None, "router-form"),
    ]
    assert "eui" not in result.diagnostic_documents[1]["data"]["attributes"]
    assert result.unretrieved == [{"id": uid(5), "reason": "result-missing"}]
    assert {issue["id"]: issue["reason"] for issue in result.invalid} == {
        uid(2): "duplicate-identity", uid(3): "invalid-eui", uid(4): "invalid-ext-address",
        uid(6): "unexpected-diagnostic-resource", uid(7): "unexpected-diagnostic-resource",
        uid(8): "invalid-rloc16",
    }
    merged = rest.merge_multicast_ladder_results([result])
    assert all(row["multicast"]["conflicts"][0]["reason"] == "identity-conflict" for row in merged["items"])


@pytest.mark.parametrize(("limit", "missing_reason"), [(1, "max-results-reached"), (3, "retrieval-budget-exhausted")])
def test_retrieval_accounts_for_references_outside_limits(wire, limit, missing_reason):
    clock = [0.0]

    def first():
        if limit != 1:
            clock[0] += 59
        return diagnostic(1)

    def second():
        clock[0] += 2
        return diagnostic(2, EXT2)

    calls = wire(*level(101, [ref(1), ref(2), ref(3)], first, second), clock=clock)
    result = rest.OTBRRestApiClient(timeout=90).fetch_multicast_diagnostics(
        FF33, types=[0, 1], max_results=limit, deadline=65,
    )
    assert result.outcome == "partial"
    assert result.unretrieved == [{"id": uid(n), "reason": missing_reason} for n in (2, 3)]
    assert [call[3] for call in calls[3:]] == ([60.0] if limit == 1 else [60.0, 1.0])


def test_retrieval_retry_after_cannot_extend_the_retrieval_deadline(wire):
    clock = [0.0]

    def throttled():
        clock[0] += 59
        return HTTPError("http://example.test", 429, "busy", {"Retry-After": "30"}, None)

    calls = wire(*level(101, [ref(1), ref(2)], throttled), clock=clock)
    result = rest.OTBRRestApiClient().fetch_multicast_diagnostics(FF33, types=[1])
    assert clock[0] == 60.0
    assert len(calls) == 4
    assert result.outcome == "results-unavailable"
    assert result.unretrieved == [
        {"id": uid(n), "reason": "retrieval-budget-exhausted"} for n in (1, 2)
    ]


def test_post_and_poll_share_one_deadline(wire):
    clock = [0.0]

    def submit():
        clock[0] = 18
        return {"data": [action(status="pending")]}

    calls = wire({"data": []}, submit, {"data": action(status="active")}, clock=clock)
    result = rest.OTBRRestApiClient(timeout=90).fetch_multicast_diagnostics_ladder(
        FF33, deadline=22,
    )
    assert [entry.outcome for entry in result] == ["poll-timeout", "not-run", "not-run"]
    assert [call[3] for call in calls] == [22.0, 20.0, 2.0]
    assert result[0].action_id == uid(101)
    assert result[0].elapsed_s == 20


@pytest.mark.parametrize(("responses", "outcome", "exit_code", "posts", "action_id"), [
    ([{"data": [action(status="active")]}], "server-busy", 4, 0, None),
    ([{"data": [action(status={})]}], "contention-check-failed", 5, 0, None),
    ([503], "contention-check-failed", 4, 0, None),
    ([{"data": []}, URLError(TimeoutError())], "submit-indeterminate", 3, 1, None),
    ([{"data": []}, {"data": []}], "submit-indeterminate", 5, 1, None),
    (level(101, [])[:2] + [404], "action-status-unverified", 4, 1, uid(101)),
    (level(101, [])[:2] + [{"data": action(102, ids=[])}], "action-status-unverified", 5, 1, uid(101)),
    (level(101, [])[:2] + [{"data": action(resource_type="getEnergyScanTask")}],
     "action-status-unverified", 5, 1, uid(101)),
    (level(101, [])[:2] + [{"data": action(status=["bad"])}], "action-status-unverified", 5, 1, uid(101)),
])
def test_ladder_stops_without_retrying_or_starting_later_levels(wire, responses, outcome, exit_code, posts, action_id):
    calls = wire(*responses)
    result = rest.OTBRRestApiClient(retries=4).fetch_multicast_diagnostics_ladder(FF33)
    assert [entry.outcome for entry in result] == [outcome, "not-run", "not-run"]
    assert [entry.reason for entry in result[1:]] == [outcome, outcome]
    assert result[0].exit_code == exit_code
    assert result[0].action_id == action_id
    assert len(calls) == len(responses)
    assert sum(method == "POST" for method, *_ in calls) == posts


def test_ladder_continues_after_definitive_rejection_and_empty_completion(wire):
    calls = wire({"data": []}, 422, *level(102, []), *level(103, [ref(1)], diagnostic(1)))
    result = rest.OTBRRestApiClient().fetch_multicast_diagnostics_ladder(FF33)
    assert [entry.outcome for entry in result] == ["server-rejected", "completed-empty", "completed"]
    assert result[0].exit_code == 4
    assert [entry.action_id for entry in result] == [None, uid(102), uid(103)]
    submitted = [json.loads(body)["data"][0]["attributes"] for method, _, body, _ in calls if method == "POST"]
    assert [attrs["types"] for attrs in submitted] == [
        ["extAddress", "rloc16", "mode", "ipv6Addresses", "eui"],
        ["extAddress", "rloc16", "mode", "ipv6Addresses"],
        ["extAddress", "rloc16", "mode"],
    ]
    assert all(attrs["destination"] == FF33 and attrs["timeout"] == 15 for attrs in submitted)
    assert [calls[i - 1][:2] for i, call in enumerate(calls) if call[0] == "POST"] == [
        ("GET", "/api/actions"),
    ] * 3


def test_ladder_merge_retains_first_values_and_attributes_conflicts(wire):
    calls = wire(
        *level(101, [ref(1)], diagnostic(1, eui=EUI.upper(), mode={"fullNetworkData": False})),
        *level(102, [ref(2), ref(3)], diagnostic(2, eui="1" * 16, rloc="0x1001", ipv6Addresses=["fd00::1"]),
               diagnostic(3, EXT2, "0x1001")),
        *level(103, [ref(4)], diagnostic(4, EXT3, "0x1002")),
    )
    levels = rest.OTBRRestApiClient().fetch_multicast_diagnostics_ladder(FF33)
    assert sum(method == "POST" for method, *_ in calls) == 3
    result = rest.merge_multicast_ladder_results(levels)
    assert [(row["extAddress"], row["rloc16"]) for row in result["items"]] == [
        (EXT1, "0x1000"), (EXT2, "0x1001"), (EXT3, "0x1002"),
    ]
    item = result["items"][0]
    assert item["eui"] == EUI
    assert item["ipv6Addresses"] == ["fd00::1"]
    assert item["mode"] == {"fullNetworkData": False}
    assert item["multicast"]["diagnosticIds"] == {"L1": uid(1), "L2": uid(2)}
    assert [e["reason"] for e in item["multicast"]["conflicts"]] == [
        "rloc16-changed", "eui-conflict", "identity-conflict",
    ]
    assert item["multicast"]["conflicts"][1]["diagnosticId"] == uid(2)
    assert result["mergedCount"] == 3
    assert result["mergedEuiCount"] == 1
    assert [(row["actionId"], row["resultCount"], row["validCount"], row["newResponders"]) for row in result["ladder"]] == [
        (uid(101), 1, 1, 1), (uid(102), 2, 2, 1), (uid(103), 1, 1, 1),
    ]


@pytest.mark.parametrize("prefix", [PREFIX, "FDDE:AD00:BEEF:0000:0000:0000:0000:0000/64"])
def test_group_derivation_and_scope_metadata(wire, caplog, prefix):
    calls = wire(dataset(prefix, extPanId="12:34:56:78:90:ab:cd:ef"))
    caplog.set_level(logging.DEBUG)
    scope = rest.OTBRRestApiClient(default_raw=True, log_thread_secrets=True).read_multicast_scope(
        require_prefix=True,
    )
    assert rest.build_all_thread_nodes_group(prefix) == FF33
    assert scope.metadata() == {
        "meshLocalPrefix": "fdde:ad00:beef::/64", "extPanId": "1234567890abcdef",
        "activeTimestamp": {"seconds": 1, "ticks": 2, "authoritative": False},
    }
    assert [call[:2] for call in calls] == [("GET", "/node/dataset/active")]
    assert NETWORK_KEY not in caplog.text and PSKC not in caplog.text


@pytest.mark.parametrize("response", [
    None, {}, "not JSON", dataset(None), dataset("fdde::/48"), dataset("fdde::1/64"),
    dataset("fdde::%eth0/64"),
])
def test_unusable_current_prefix_fails_resolution(wire, response):
    calls = wire(response)
    with pytest.raises(rest.OTBRInvalidResponseError):
        rest.OTBRRestApiClient().read_multicast_scope(require_prefix=True)
    assert len(calls) == 1


def test_failed_dataset_response_has_no_sensitive_error_body(wire, caplog):
    calls = wire(dataset_error)
    caplog.set_level(logging.DEBUG)
    with pytest.raises(rest.OTBRHTTPError) as raised:
        rest.OTBRRestApiClient(default_raw=True, log_thread_secrets=True).read_multicast_scope(
            require_prefix=True,
        )
    assert raised.value.status_code == 503
    assert raised.value.body is None
    for secret in (NETWORK_KEY, PSKC):
        assert secret not in str(raised.value) + caplog.text
    assert len(calls) == 1


def paths(directory, group):
    return tuple(directory / filename for filename in dispatcher.MULTICAST_OUTPUT_FILES[group])


def command(directory, group, *flags, global_flags=()):
    return [
        "--datadir", str(directory), *global_flags,
        "diagnostics", "multicast", "--group", group, *flags,
    ]


def test_default_groups_use_isolated_snapshots_and_linked_level_evidence(wire, tmp_path, caplog, capsys):
    caplog.set_level(logging.INFO)
    calls = wire(dataset(), *ladder(), dataset(), *ladder(), dataset())
    assert cli.main(command(tmp_path, "ff03")) == 0
    ff03_path, ff03_outcome = paths(tmp_path, "ff03")
    ff03_bytes = ff03_path.read_bytes()
    assert td_cli.main(["otbr-restapi", *command(
        tmp_path, "ff33", "--expect-mesh-local-prefix", "FDDE:AD00:BEEF::/64",
        "--poll-interval", "0.5", global_flags=["--url", "http://example.test:8081"],
    )]) == 0
    ff33_path, ff33_outcome = paths(tmp_path, "ff33")
    assert ff03_path.read_bytes() == ff03_bytes
    assert len(calls) == 29
    for snapshot_file, outcome_file, group in [(ff03_path, ff03_outcome, "ff03::1"), (ff33_path, ff33_outcome, FF33)]:
        snapshot, outcome = [json.loads(path.read_text()) for path in (snapshot_file, outcome_file)]
        assert snapshot["meta"]["multicast"]["group"] == group
        assert outcome["outcome"] == "completed"
        assert outcome["snapshotWrite"] == "saved"
        assert outcome["items"] == snapshot["items"]
        assert outcome["coverage"] == "observed-responders-only"
        assert outcome["extPanId"] == "1234567890abcdef"
        assert [(row["extAddress"], row["rloc16Form"], row.get("eui")) for row in snapshot["items"]] == [
            (EXT1, "router-form", EUI), (EXT2, "child-form", None), (EXT3, "child-form", None),
        ]
        assert all(not {"role", "isRouter", "isChild", "isLeader"} & row.keys() for row in snapshot["items"])
        assert [row["actionId"] for row in outcome["ladder"]] == [uid(101), uid(102), uid(103)]
    expected_group = ["ff03::1"] * 3 + [FF33] * 3
    assert [json.loads(body)["data"][0]["attributes"]["destination"]
            for method, _, body, _ in calls if method == "POST"] == expected_group
    assert sum('event="step_start"' in line for line in caplog.messages) == 6
    assert sum('event="step_end"' in line for line in caplog.messages) == 6
    assert sum('event="collector_summary"' in line for line in caplog.messages) == 2
    assert capsys.readouterr().err.count("snapshot saved") == 2


@pytest.mark.parametrize(("responses", "statuses", "expected", "exit_code", "disposition"), [
    (
        level(101, []) + level(102, []) + level(103, []),
        ["completed-empty"] * 3, "completed-empty", 0, "retained-previous",
    ),
    (
        level(101, [ref(1)], diagnostic(1)) + level(102, []) + level(103, [ref(3)], diagnostic(3, EXT3)),
        ["completed", "completed-empty", "completed"], "incomplete", 5, "retained-previous",
    ),
    (
        level(101, [ref(1)], diagnostic(1)) + [{"data": []}, 422] + level(103, [ref(3)], diagnostic(3, EXT3)),
        ["completed", "server-rejected", "completed"], "incomplete", 4, "retained-previous",
    ),
    (
        [{"data": []}, URLError(TimeoutError())],
        ["submit-indeterminate", "not-run", "not-run"], "incomplete", 3, "retained-previous",
    ),
    (
        level(101, [ref(1)], diagnostic(1)) + level(102, [ref(2), ref(3)], diagnostic(2, EXT2), 404)
        + level(103, [ref(4)], diagnostic(4, EXT3)),
        ["completed", "partial", "completed"], "partial", 0, "saved",
    ),
    (
        level(101, []) + level(102, [ref(2)], diagnostic(2))
        + [{"data": [action(103, status="active")]}],
        ["completed-empty", "completed", "server-busy"], "partial", 0, "saved",
    ),
])
def test_run_outcome_controls_snapshot_even_when_other_levels_have_data(
    wire, tmp_path, capsys, responses, statuses, expected, exit_code, disposition,
):
    snapshot, companion = paths(tmp_path, "ff03")
    snapshot.write_bytes(PREVIOUS)
    wire(dataset(), *responses)
    assert cli.main(command(tmp_path, "ff03")) == exit_code
    outcome = json.loads(companion.read_text())
    assert outcome["outcome"] == expected
    assert outcome["exitCode"] == exit_code
    assert outcome["snapshotWrite"] == disposition
    assert [row["outcome"] for row in outcome["ladder"]] == statuses
    stderr = capsys.readouterr().err
    if disposition == "saved":
        assert json.loads(snapshot.read_text())["meta"]["multicast"]["partial"] is True
    else:
        assert snapshot.read_bytes() == PREVIOUS
        assert "saved" not in stderr.lower()
    assert disposition in stderr


@pytest.mark.parametrize(("response", "flags", "outcome", "exit_code"), [
    (None, (), "group-unresolved", 5),
    ({}, (), "group-unresolved", 5),
    (dataset("fdde::1/64"), (), "group-unresolved", 5),
    (URLError("not reachable"), (), "group-unresolved", 3),
    (dataset_error, (), "group-unresolved", 4),
    (dataset(), ("--expect-mesh-local-prefix", "fd01::/64"), "prefix-mismatch", 2),
])
def test_ff33_preflight_never_posts_without_resolved_and_expected_scope(
    wire, tmp_path, caplog, capsys, response, flags, outcome, exit_code,
):
    caplog.set_level(logging.DEBUG)
    calls = wire(response)
    snapshot, outcome_path = paths(tmp_path, "ff33")
    snapshot.write_bytes(PREVIOUS)
    assert cli.main(command(tmp_path, "ff33", *flags, global_flags=[
        "--debug", "--raw", "--log-thread-secrets",
    ])) == exit_code
    assert [call[:2] for call in calls] == [("GET", "/node/dataset/active")]
    assert snapshot.read_bytes() == PREVIOUS
    content = outcome_path.read_text()
    evidence = json.loads(content)
    assert evidence["outcome"] == outcome
    assert evidence["snapshotWrite"] == "retained-previous"
    assert [row["reason"] for row in evidence["ladder"]] == [outcome] * 3
    stdout, stderr = capsys.readouterr()
    for secret in (NETWORK_KEY, PSKC):
        assert secret not in content + stdout + stderr + caplog.text


@pytest.mark.parametrize(("after", "outcome"), [
    (dataset("fdde:ad00:beef:1::/64"), "network-scope-changed"),
    (dataset(extPanId="e234567890abcdef"), "network-scope-changed"),
    (dataset(extPanId=None), "network-scope-unverified"),
    ({"meshLocalPrefix": PREFIX}, "network-scope-unverified"),
    (None, "network-scope-unverified"),
    (dataset_error, "network-scope-unverified"),
])
def test_ff33_scope_failure_after_usable_l2_preserves_snapshot(wire, tmp_path, after, outcome):
    calls = wire(dataset(), *ladder(), after)
    snapshot, outcome_path = paths(tmp_path, "ff33")
    snapshot.write_bytes(PREVIOUS)
    assert cli.main(command(tmp_path, "ff33")) == 5
    assert snapshot.read_bytes() == PREVIOUS
    evidence = json.loads(outcome_path.read_text())
    assert evidence["outcome"] == outcome
    assert evidence["ladder"][1]["validCount"] == 2
    assert evidence["mergedCount"] == 3
    assert len(evidence["items"]) == 3
    assert [calls[0][:2], calls[-1][:2]] == [("GET", "/node/dataset/active")] * 2


def test_ff33_both_extended_pan_ids_absent_does_not_block_partial_publication(wire, tmp_path):
    calls = wire({"meshLocalPrefix": PREFIX}, *level(101, []),
                 *level(102, [ref(1), ref(2)], diagnostic(1), 404), *level(103, []),
                 {"meshLocalPrefix": "FDDE:AD00:BEEF::/64", "activeTimestamp": {"seconds": 2}})
    assert cli.main(command(tmp_path, "ff33")) == 0
    snapshot, outcome = paths(tmp_path, "ff33")
    assert json.loads(outcome.read_text())["outcome"] == "partial"
    assert json.loads(snapshot.read_text())["meta"]["multicast"]["partial"] is True
    assert calls[-1][1] == "/node/dataset/active"


def test_ff33_scope_is_rechecked_after_indeterminate_post_but_not_when_busy(wire, tmp_path):
    calls = wire(dataset(), {"data": []}, URLError("submit timed out"), dataset())
    assert cli.main(command(tmp_path, "ff33")) == 3
    assert calls[-1][:2] == ("GET", "/node/dataset/active")
    calls = wire(dataset(), {"data": [action(status="pending")]})
    assert cli.main(command(tmp_path, "ff33")) == 4
    assert len(calls) == 2


def test_trial_and_raw_stdout_leave_snapshot_unchanged(wire, tmp_path, caplog, capsys):
    caplog.set_level(logging.DEBUG)
    snapshot, _ = paths(tmp_path, "ff33")
    snapshot.write_bytes(PREVIOUS)
    dest = tmp_path / "isolated.json"
    dest.write_bytes(PREVIOUS)
    trial = level(101, [ref(1)], diagnostic(1, eui=EUI))
    calls = wire(dataset_error, *trial, dataset(), *trial, dataset())
    assert cli.main(command(tmp_path, "ff03", "--types", "0", "1",
                            global_flags=["--output", str(dest), "--no-auto-output",
                                          "--raw", "--debug", "--log-thread-secrets"])) == 0
    outcome = json.loads(dest.with_suffix(".outcome.json").read_text())
    assert outcome["mode"] == "single"
    assert outcome["types"] == ["extAddress", "rloc16"]
    assert outcome["ladder"][0]["level"] == "custom"
    assert outcome["snapshotWrite"] == "skipped-non-default-types"
    assert dest.read_bytes() == PREVIOUS

    before = set(tmp_path.iterdir())
    assert td_cli.main(["otbr-restapi", *command(
        tmp_path, "ff33", "--types", "0", "1",
        global_flags=["--raw", "--no-auto-output", "--debug", "--log-thread-secrets"],
    )]) == 0
    stdout, stderr = capsys.readouterr()
    payload = json.loads(stdout)
    assert payload["outcome"]["snapshotWrite"] == "skipped-non-default-types"
    assert payload["raw"][0]["action"]["data"]["id"] == uid(101)
    assert "attributes" not in payload["items"][0]
    assert snapshot.read_bytes() == PREVIOUS
    log_path = tmp_path / CLI_LOG_NAME
    assert set(tmp_path.iterdir()) - {log_path} == before - {log_path}
    assert sum(call[0] == "POST" for call in calls) == 2
    for secret in (NETWORK_KEY, PSKC):
        assert secret not in stdout + stderr + json.dumps(outcome) + caplog.text


@pytest.mark.parametrize(("group", "flags"), [
    ("ff03", ["--expect-mesh-local-prefix", PREFIX]),
    ("ff33", ["--expect-mesh-local-prefix", "fd00::1/64"]),
    ("ff33", ["--types", "29"]),
    ("ff33", ["--task-timeout", "61"]),
    ("ff33", ["--poll-timeout", "19.9"]),
    ("ff33", ["--poll-interval", "nan"]),
    ("ff33", ["--max-results", "0"]),
])
def test_cli_rejects_invalid_multicast_options_before_io(wire, tmp_path, group, flags):
    calls = wire()
    assert cli.main(command(tmp_path, group, *flags)) == 2
    assert not calls


def test_cli_requires_explicit_group(wire, tmp_path):
    calls = wire()
    assert cli.main(["--datadir", str(tmp_path), "diagnostics", "multicast"]) == 2
    assert not calls


def test_existing_cli_does_not_expose_ipv6_diagnostic_destinations(wire, tmp_path):
    calls = wire()
    assert cli.main([
        "--datadir", str(tmp_path), "diagnostics", "fetch",
        "--device-id", "fd00::1", "--destination-type", "ipv6",
    ]) == 2
    assert not calls


ROUTER, MTD, FTD, ORPHAN = "a1" * 8, "b2" * 8, "c3" * 8, "d4" * 8
MTD_MODE = {"fullThreadDevice": False, "rxOnWhenIdle": False, "fullNetworkData": False}
FTD_MODE = {"fullThreadDevice": True, "rxOnWhenIdle": True, "fullNetworkData": True}
RICH_ROUTER = {
    "extAddress": ROUTER, "rloc16": "0x0400", "mode": FTD_MODE, "ipv6Addresses": ["fd00::4"],
    "route": {}, "childTable": [{"childId": 1, "mode": MTD_MODE}, {"childId": 2, "mode": MTD_MODE}],
}


def mc(name, *items, outcome="completed"):
    number = 900 + sum(map(ord, name))
    result = rest.MulticastLevelResult(name, [], outcome=outcome, action_id=uid(number),
                                       post_attempted=outcome != "server-busy")
    result.items = [{"id": uid(number * 10 + index), "type": "networkDiagnostics", **item}
                    for index, item in enumerate(items)]
    return result


def mtd(ext=MTD, rloc="0x0401", **fields):
    return {"extAddress": ext, "rloc16": rloc, "mode": MTD_MODE, "ipv6Addresses": ["fd00::1"], **fields}


def test_hybrid_coverage_follows_cli_router_and_child_rules():
    sparse = {"extAddress": "e5" * 8, "rloc16": "0x0800", "mode": FTD_MODE}
    coverage = rest.build_multicast_coverage([
        mc("A1", RICH_ROUTER, sparse),
        mc("A2", {"extAddress": FTD, "rloc16": "0x0403", "mode": FTD_MODE,
                  "ipv6Addresses": ["fd00::3"], "macCounters": {"ifInUnicast": 1}}),
        mc("L1", mtd(), {**sparse, "extAddress": "f6" * 8, "rloc16": "0x0c00",
                         "ipv6Addresses": ["fd00::6"], "eui": EUI},
           mtd("17" * 8, "0x0405"), mtd("18" * 8, "0x0405")),
    ])

    assert coverage.router_record(ROUTER, require_child_table=True)["childTable"]
    assert coverage.router_record("e5" * 8, require_child_table=False) is None  # three TLVs only
    assert coverage.router_record("f6" * 8, require_child_table=False) is None  # ff33 fields do not count
    assert coverage.child_record(MTD, "mtd", fast=True, detail=False) is not None
    assert coverage.child_record(MTD, "mtd", fast=True, detail=True) is None
    assert coverage.child_record(MTD, "ftd", fast=True, detail=False) is None
    assert coverage.child_record(MTD, "unknown", fast=True, detail=False) is None
    assert coverage.child_record(FTD, "ftd", fast=True, detail=False) is not None
    assert coverage.child_record(FTD, "mtd", fast=True, detail=False) is not None  # roster class wins, as in CLI
    assert coverage.child_record("17" * 8, "mtd", fast=True, detail=False) is None  # rloc16 conflict
    assert coverage.rloc_owner(0x0405) is None and coverage.rloc_owner(0x0401) == MTD
    assert coverage.item(coverage.records[ROUTER])["collection"] == {
        "stages": ["A1"], "actionIds": {"A1": coverage.action_ids["A1"]},
        "diagnosticIds": {"A1": coverage.records[ROUTER]["id"]},
    }


def test_fetch_all_uses_multicast_coverage_before_zero_iid_skip_and_expansion(monkeypatch):
    client = rest.OTBRRestApiClient(base_url="http://example.test")
    unicast = []
    monkeypatch.setattr(client, "_fetch_diagnostic_attempts",
                        lambda device_id, *a, **k: unicast.append(device_id) or (None, [], [], rest.OTBRInvalidResponseError("no")))
    monkeypatch.setattr(client, "_fetch_mode_aware_diagnostic_attempts",
                        lambda device_id, *a, **k: pytest.fail(f"unexpected child unicast {device_id}"))
    monkeypatch.setattr(client, "_collect_rloc_target",
                        lambda target, *a, **k: pytest.fail(f"unexpected RLOC query {target.destination}"))
    coverage = rest.build_multicast_coverage([
        mc("A1", RICH_ROUTER), mc("L1", mtd(), mtd(ORPHAN, "0x0402"),
                                 {**RICH_ROUTER, "extAddress": "e5" * 8, "rloc16": "0x0800"}),
    ])

    outcome = client.fetch_all_devices_diagnostics(
        [
            {"id": ROUTER, "role": "router"},
            {"id": MTD, "role": "child", "mode": MTD_MODE, "mlEidIid": "0" * 16},
            {"id": "e5" * 8, "role": "router"},
        ],
        child_collection_policy="mode-aware", children_expand_by_rloc=True,
        multicast_coverage=coverage,
    )

    assert unicast == ["e5" * 8]  # ff33-only router reply still needs unicast
    results = {record["deviceId"]: record for record in outcome["deviceResults"]}
    for ext in (ROUTER, MTD):
        assert results[ext]["status"] == "completed"
        assert results[ext]["coverageResult"] == "multicast-satisfied"
        assert results[ext]["attempts"] == 0 and "action" not in results[ext]
    assert results["e5" * 8]["status"] == "failed"
    targets = {record["rloc16"]: record for record in outcome["childrenExpansion"]["results"]}
    assert targets["0x0401"]["reasonCode"] == "already_collected"
    assert targets["0x0402"]["reasonCode"] == "multicast_satisfied"
    assert targets["0x0402"]["extAddress"] == ORPHAN
    assert outcome["childrenExpansion"]["attemptedCount"] == 0
    assert {item["extAddress"] for item in outcome["items"]} == {ROUTER, MTD, ORPHAN}
    assert all("multicast" not in item and "collection" in item for item in outcome["items"])


def test_fetch_all_rejects_multicast_rloc_that_contradicts_inventory(monkeypatch):
    client = rest.OTBRRestApiClient(base_url="http://example.test")
    unicast = []
    monkeypatch.setattr(client, "_fetch_diagnostic_attempts",
                        lambda device_id, *a, **k: unicast.append(device_id) or (None, [], [], rest.OTBRInvalidResponseError("no")))
    outcome = client.fetch_all_devices_diagnostics(
        [{"id": ROUTER, "role": "router", "rloc16": "0x0800"}],
        child_collection_policy="mode-aware",
        multicast_coverage=rest.build_multicast_coverage([mc("A1", RICH_ROUTER)]),
    )
    assert unicast == [ROUTER] and outcome["items"] == []


def _hybrid_client(monkeypatch, ladders, scopes):
    client = rest.OTBRRestApiClient(base_url="http://example.test")
    calls, captured = [], {}
    monkeypatch.setattr(client, "fetch_device_collection", lambda **k: calls.append("inventory") or [
        {"id": ROUTER, "role": "router"}, {"id": MTD, "role": "child", "mode": MTD_MODE},
    ])
    monkeypatch.setattr(client, "delete_all_diagnostics", lambda: calls.append("clear"))
    scope_iter = iter(scopes)

    def read_scope(*, require_prefix):
        calls.append("scope")
        value = next(scope_iter)
        if isinstance(value, Exception):
            raise value
        return value

    def ladder(group, *, levels, **kwargs):
        names = [name for name, _ in levels]
        calls.append((group, names))
        return [ladders[name] for name in names]

    def fetch_all(devices, **kwargs):
        calls.append("unicast")
        captured.update(kwargs)
        return {"items": [], "deviceResults": [], "attemptedCount": 0}

    monkeypatch.setattr(client, "read_multicast_scope", read_scope)
    monkeypatch.setattr(client, "fetch_multicast_diagnostics_ladder", ladder)
    monkeypatch.setattr(client, "fetch_all_devices_diagnostics", fetch_all)
    return client, calls, captured


def scope(prefix="fdde:ad00:beef:0::/64", ext_pan_id="1234567890abcdef"):
    return rest.MulticastScope(prefix, ext_pan_id, False)


def test_hybrid_dispatch_orders_stages_and_skips_a2_when_routers_are_covered(monkeypatch):
    ladders = {"A1": mc("A1", RICH_ROUTER), "L1": mc("L1", mtd()), "L2": mc("L2"), "L3": mc("L3")}
    client, calls, captured = _hybrid_client(monkeypatch, ladders, [scope(), scope()])
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--multicast-hybrid", "--items-only"])

    dispatcher.dispatch_diagnostics(client, args, False, None)

    assert calls == [
        "clear", ("ff03::1", ["A1"]), "inventory", "scope",
        (FF33, ["L1", "L2", "L3"]),
        "scope", "unicast",
    ]
    assert captured["clear_diagnostics"] is False
    coverage = captured["multicast_coverage"]
    assert coverage.child_record(MTD, "mtd", fast=True, detail=False) is not None


@pytest.mark.parametrize("changed", [True, False])
def test_hybrid_dispatch_runs_a2_and_discards_ff33_after_scope_change(monkeypatch, changed):
    after = scope(ext_pan_id="fedcba0987654321") if changed else rest.OTBRConnectionError("down")
    ladders = {"A1": mc("A1"), "A2": mc("A2", RICH_ROUTER),
               "L1": mc("L1", mtd()), "L2": mc("L2"), "L3": mc("L3")}
    client, calls, captured = _hybrid_client(monkeypatch, ladders, [scope(), after])
    args = cli.build_parser().parse_args([
        "diagnostics", "fetch-all", "--multicast-hybrid", "--preserve-diagnostics", "--items-only",
    ])

    dispatcher.dispatch_diagnostics(client, args, False, None)

    assert ("ff03::1", ["A2"]) in calls and "clear" not in calls
    coverage = captured["multicast_coverage"]
    assert coverage.router_record(ROUTER, require_child_table=True) is not None
    assert MTD not in coverage.records


@pytest.mark.parametrize("stop", ["server-busy", "poll-timeout", "submit-indeterminate"])
def test_hybrid_dispatch_stops_without_unicast_when_action_may_be_active(monkeypatch, stop):
    client, calls, _ = _hybrid_client(monkeypatch, {"A1": mc("A1", outcome=stop)}, [])
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--multicast-hybrid"])

    with pytest.raises(rest.OTBRActionError, match=stop):
        dispatcher.dispatch_diagnostics(client, args, False, None)
    assert "unicast" not in calls and "scope" not in calls


def _checkpoint_timeline(path):
    return {row["extAddress"] for row in json.loads(path.read_text())} if path.exists() else set()


@pytest.mark.parametrize("case, digest", [
    ("hybrid", "f7daa4853f547465a62cc68f23075c663d713e7edd71c43c464c2a722f6c6c9a"),
    ("items", "fb2e689106e52778a3deb90c54dd5b6e86a479a898f0b69b02cb4eb55a1157c6"),
    ("unicast", "301f9b64180a95337d24eb507e46fe1fed1cdb800f9806949e9f72d1cac2d5a5"),
    ("raw", "1febe52cbcd4649be0bad519e82d92de8ffc6dfcf35fc9d23cb2d941be0c0f2d"),
    ("topology", "fb2e689106e52778a3deb90c54dd5b6e86a479a898f0b69b02cb4eb55a1157c6"),
    ("topology-no-enrich", "fb2e689106e52778a3deb90c54dd5b6e86a479a898f0b69b02cb4eb55a1157c6"),
])
def test_diagnostics_checkpoint_final_byte_baseline(monkeypatch, tmp_path, case, digest):
    import otbr_restapi_topology as topology

    ladders = {"A1": mc("A1", RICH_ROUTER), "L1": mc("L1", mtd()), "L2": mc("L2"), "L3": mc("L3")}
    client, _, _ = _hybrid_client(monkeypatch, ladders, [scope(), scope()])
    monkeypatch.setattr(dispatcher.time, "monotonic", lambda: 10.0)
    checkpoint = tmp_path / "td-otbr-restapi-diagnostics-fetch-all.partial.json"
    timeline = []

    def sweep(_devices, *, on_checkpoint, on_pass_checkpoint, multicast_coverage, **kwargs):
        rows = [{"extAddress": ROUTER, "rloc16": "0x0400",
                 "networkData": {"prefixes": [{"borderRouter": [{"rloc16": "0x0400"}]}]}}]
        on_pass_checkpoint(rows, 1, 2, ROUTER, "fast")
        timeline.append(checkpoint.read_bytes())
        on_checkpoint(rows, 1, 2, ROUTER, "completed")
        timeline.append(checkpoint.read_bytes())
        rows.append(multicast_coverage.item(multicast_coverage.records[MTD])
                    if multicast_coverage else mtd())
        on_checkpoint(rows, 2, 2, MTD, "completed")
        timeline.append(checkpoint.read_bytes())
        return {"items": rows, "deviceResults": [], "attemptedCount": 2}

    monkeypatch.setattr(client, "fetch_all_devices_diagnostics", sweep)
    output = tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
    if case.startswith("topology"):
        monkeypatch.setattr(client, "list_devices", lambda **kwargs: [{"id": ROUTER, "role": "router"}])
        flags = ["--no-enrich-mac-counters"] if case.endswith("no-enrich") else []
        args = cli.build_parser().parse_args([
            "topology", "--skip-devices", "--skip-mesh-diagnostics", "--no-update-devices", *flags,
        ])
        args.td_data_dir = tmp_path
        topology.dispatch_topology(client, args, raw_arg=False)
    else:
        flags = {"items": ["--items-only"], "unicast": ["--no-multicast-hybrid"]}.get(case, [])
        args = cli.build_parser().parse_args(["diagnostics", "fetch-all", *flags])
        args.resolved_output_path = str(output)
        dispatcher.dispatch_diagnostics(client, args, case == "raw", None)
    outcome = output.with_name(output.stem + ".outcome.json")
    values = [output.read_bytes(), outcome.read_bytes()]
    if case in {"unicast", "raw"}:
        values.extend(timeline)
    assert hashlib.sha256(b"\0".join(values)).hexdigest() == digest


def test_fetch_all_runs_hybrid_by_default(monkeypatch, tmp_path):
    ladders = {"A1": mc("A1", RICH_ROUTER), "L1": mc("L1", mtd()), "L2": mc("L2"), "L3": mc("L3")}
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--items-only"])
    output = tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
    args.resolved_output_path = str(output)
    checkpoint = output.with_name(output.stem + ".partial.json")
    timeline = []

    def level(group, *, level, **kwargs):
        timeline.append((level, _checkpoint_timeline(checkpoint)))
        return ladders[level]

    client, calls, captured = _hybrid_client(monkeypatch, ladders, [scope(), scope()])
    monkeypatch.delattr(client, "fetch_multicast_diagnostics_ladder")
    monkeypatch.setattr(client, "fetch_multicast_diagnostics", level)
    refresh_inventory = client.fetch_device_collection

    def inventory(**kwargs):
        timeline.append(("inventory", _checkpoint_timeline(checkpoint)))
        return refresh_inventory(**kwargs)

    monkeypatch.setattr(client, "fetch_device_collection", inventory)
    dispatcher.dispatch_diagnostics(client, args, False, None)
    assert calls[:2] == ["clear", "inventory"] and calls[-1] == "unicast"
    # A1 checkpoint is published before the slow inventory refresh starts.
    assert timeline[:2] == [("A1", set()), ("inventory", {ROUTER})]
    del timeline[1]
    assert timeline == [("A1", set()), *((name, {ROUTER}) for name in ("L1", "L2", "L3"))]
    assert _checkpoint_timeline(checkpoint) == {ROUTER, MTD}
    assert captured["multicast_coverage"] is not None and captured["clear_diagnostics"] is False


@pytest.mark.parametrize("scope_result", ["changed", "failed", "no-post", "verified", "stopped"])
def test_hybrid_checkpoint_publishes_only_verified_scope(monkeypatch, tmp_path, scope_result):
    a1 = mtd()
    a2 = RICH_ROUTER
    unverified_fields = {"eui": "8765432100abcdef"}
    l1 = mc("L1", mtd(**unverified_fields), mtd(FTD, "0x0402"))
    l2, l3 = mc("L2"), mc("L3")
    if scope_result == "no-post":
        l1.post_attempted = l2.post_attempted = l3.post_attempted = False
    if scope_result == "stopped":
        l1 = mc("L1", outcome="poll-timeout")
    ladders = {"A1": mc("A1", a1), "A2": mc("A2", a2), "L1": l1, "L2": l2, "L3": l3}
    after = {"changed": scope(ext_pan_id="fedcba0987654321"),
             "failed": rest.OTBRConnectionError("offline")}.get(scope_result, scope())
    client, calls, _ = _hybrid_client(monkeypatch, ladders, [scope(), after])
    output = tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
    partial = output.with_name(output.stem + ".partial.json")
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all"])
    args.resolved_output_path = str(output)
    original_scope = client.read_multicast_scope
    timeline = []
    early_payloads = []

    def record_before_verification(stage):
        timeline.append((stage, _checkpoint_timeline(partial)))
        early_payloads.extend(json.loads(partial.read_text()) if partial.exists() else [])

    def read_scope(**kwargs):
        record_before_verification("scope")
        return original_scope(**kwargs)

    def ladder(group, *, levels, **kwargs):
        record_before_verification(levels[0][0])
        return [ladders[name] for name, _ in levels]

    def sweep(_devices, *, multicast_coverage, on_checkpoint, **kwargs):
        timeline.append(("sweep", _checkpoint_timeline(partial)))
        rows = [multicast_coverage.item(record) for record in multicast_coverage.records.values()]
        on_checkpoint(rows, 1, 1, MTD, "completed")
        return {"items": rows, "deviceResults": [], "attemptedCount": 0}

    monkeypatch.setattr(client, "read_multicast_scope", read_scope)
    monkeypatch.setattr(client, "fetch_multicast_diagnostics_ladder", ladder)
    monkeypatch.setattr(client, "fetch_all_devices_diagnostics", sweep)
    if scope_result == "stopped":
        with pytest.raises(rest.OTBRActionError, match="poll-timeout"):
            dispatcher.dispatch_diagnostics(client, args, False, None)
        assert not output.exists()
    else:
        dispatcher.dispatch_diagnostics(client, args, False, None)
        assert timeline[-1] == ("sweep", {MTD, ROUTER} | ({FTD} if scope_result == "verified" else set()))
    assert timeline[:4] == [
        ("A1", set()), ("A2", {MTD}), ("scope", {MTD, ROUTER}), ("L1", {MTD, ROUTER}),
    ]
    assert calls.count("scope") == (1 if scope_result in {"no-post", "stopped"} else 2)
    assert all(row["extAddress"] != FTD and "eui" not in row
               and all(stage.startswith("A") for stage in row["collection"]["stages"])
               for row in early_payloads)
    row = next(row for row in json.loads(partial.read_text()) if row["extAddress"] == MTD)
    if scope_result == "verified":
        assert row["eui"] == unverified_fields["eui"]
        assert "L1" in row["collection"]["stages"]
    else:
        assert "eui" not in row
        assert row["collection"]["stages"] == ["A1"]
        assert FTD not in _checkpoint_timeline(partial)


@pytest.mark.parametrize("stage", ["A2", "L1"])
def test_overlay_withdraws_conflicting_seed_and_unicast_can_replace_it(tmp_path, caplog, stage):
    path = tmp_path / "diagnostics.partial.json"
    caplog.set_level(logging.INFO)
    overlay = dispatcher._DiagnosticCheckpointOverlay(lambda rows: None, path, "test", raw=False)
    first = mc("A1", mtd())
    overlay.seed(rest.build_multicast_coverage([first]), "hybrid-A1")
    assert _checkpoint_timeline(path) == {MTD}
    overlay.seed(rest.build_multicast_coverage([first, mc(stage, mtd(rloc="0x0801"))]), "hybrid-next")
    assert json.loads(path.read_text()) == []
    assert 'records=1 disposition="withdrawn"' in caplog.text
    overlay.write([mtd(rloc="0x0c01")], "device")
    assert json.loads(path.read_text())[0]["rloc16"] == "0x0c01"


def test_overlay_retry_order_isolation_and_detail_replacement(monkeypatch, tmp_path):
    path = tmp_path / "diagnostics.partial.json"
    coverage = rest.build_multicast_coverage([mc("A1", mtd(), mtd(FTD, "0x0402"), RICH_ROUTER)])
    original = dispatcher.save_checkpoint_json
    attempts = []

    def save(payload, *args, **kwargs):
        attempts.append(payload)
        if len(attempts) == 1:
            raise OSError("disk full")
        return original(payload, *args, **kwargs)

    def enrich(rows):
        for row in rows:
            if "mode" in row:
                row["mode"]["tag"] = "prepared"

    monkeypatch.setattr(dispatcher, "save_checkpoint_json", save)
    overlay = dispatcher._DiagnosticCheckpointOverlay(
        enrich, path, "test", raw=False, device_ids=[MTD.upper(), FTD],
    )
    overlay.seed(coverage, "hybrid-A1")
    assert not path.exists()
    overlay.seed(coverage, "hybrid-A1")
    assert attempts[0] == attempts[1]
    assert _checkpoint_timeline(path) == {MTD, FTD}
    assert "tag" not in coverage.records[MTD]["mode"]

    # Use independent copies of live items, as a diagnostic reply would.
    rows = [json.loads(json.dumps(coverage.item(coverage.records[ext]))) for ext in (FTD, MTD)]
    overlay.write(rows[:1], "device")
    overlay.write(rows, "device")
    assert len(attempts) == 2
    rows[1] = mtd(rloc="0x0801")
    rows.append(mtd(ORPHAN, "0x0403"))
    overlay.write(rows, "pass:fast")
    assert [row["extAddress"] for row in attempts[-1]] == [MTD, FTD, ORPHAN]
    assert attempts[-1][0]["rloc16"] == "0x0801"
    rows[-1] = {"vendorName": "detail"}
    overlay.write(rows, "pass:detail")
    assert [row["extAddress"] for row in attempts[-1]] == [MTD, FTD, ORPHAN]
    assert attempts[-1][-1] == {"extAddress": ORPHAN, "rloc16": "0x0403", "vendorName": "detail"}
    assert rows[-1] == {"vendorName": "detail"}


def test_topology_runs_hybrid_by_default(monkeypatch, tmp_path, caplog):
    import otbr_restapi_topology as topology

    ladders = {"A1": mc("A1", RICH_ROUTER), "L1": mc("L1", mtd()), "L2": mc("L2"), "L3": mc("L3")}
    client, calls, captured = _hybrid_client(monkeypatch, ladders, [scope(), scope()])
    monkeypatch.setattr(client, "list_devices", lambda **_kwargs: calls.append("inventory") or [
        {"id": ROUTER, "role": "router"}, {"id": MTD, "role": "child", "mode": MTD_MODE},
    ])
    saved = {}
    monkeypatch.setattr(
        topology, "_write_topology_output",
        lambda payload, path, *_args, **_kwargs: saved.__setitem__(path.name, payload),
    )
    args = cli.build_parser().parse_args([
        "topology", "--skip-devices", "--skip-mesh-diagnostics", "--no-update-devices",
    ])
    args.td_data_dir = tmp_path
    output = tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
    checkpoint = output.with_name(output.stem + ".partial.json")
    before_unicast = []
    caplog.set_level(logging.INFO)

    def sweep(_devices, *, on_checkpoint, **kwargs):
        calls.append("unicast")
        captured.update(kwargs)
        before_unicast.append(_checkpoint_timeline(checkpoint))
        rows = [mtd(rloc="0x0801")]
        on_checkpoint(rows, 1, 1, MTD, "completed")
        return {"items": rows, "deviceResults": [], "attemptedCount": 1}

    monkeypatch.setattr(client, "fetch_all_devices_diagnostics", sweep)

    topology.dispatch_topology(client, args, raw_arg=False)

    assert calls[0] == "inventory"
    assert calls[1:3] == ["clear", ("ff03::1", ["A1"])]
    assert calls[-1] == "unicast"
    assert captured["multicast_coverage"] is not None
    assert captured["clear_diagnostics"] is False
    assert before_unicast == [{ROUTER, MTD}]
    assert _checkpoint_timeline(checkpoint) == {ROUTER, MTD}
    assert 'stage="diagnostics.hybrid-A1"' in caplog.text
    assert 'stage="diagnostics.hybrid-ff33"' in caplog.text
    outcome = saved["td-otbr-restapi-diagnostics-fetch-all.outcome.json"]
    assert outcome["clearedDiagnostics"] is True
    assert outcome["multicastHybrid"]["groups"]["ff03"] == "ff03::1"


@pytest.mark.parametrize("topology_run", [False, True])
def test_retained_final_leaves_newer_hybrid_checkpoint(monkeypatch, tmp_path, topology_run):
    import otbr_restapi_topology as topology
    from td_webserver import _build_checkpoint_poll_metadata

    ladders = {"A1": mc("A1", RICH_ROUTER), "L1": mc("L1"), "L2": mc("L2"), "L3": mc("L3")}
    client, _, _ = _hybrid_client(monkeypatch, ladders, [scope(), scope()])
    output = tmp_path / OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
    checkpoint = output.with_name(output.stem + ".partial.json")
    output.write_bytes(PREVIOUS)
    os.utime(output, (100, 100))

    def sweep(_devices, *, on_checkpoint, **kwargs):
        rows = []
        on_checkpoint(rows, 1, 1, ROUTER, "skipped")
        return {"items": rows, "deviceResults": [
            {"skipReasonCode": "unresolved_mesh_local_iid", "status": "skipped"},
        ], "attemptedCount": 0}

    monkeypatch.setattr(client, "fetch_all_devices_diagnostics", sweep)
    if topology_run:
        monkeypatch.setattr(client, "list_devices", lambda **kwargs: [{"id": ROUTER, "role": "router"}])
        args = cli.build_parser().parse_args([
            "topology", "--skip-devices", "--skip-mesh-diagnostics", "--no-update-devices",
        ])
        args.td_data_dir = tmp_path
        topology.dispatch_topology(client, args, raw_arg=False)
    else:
        args = cli.build_parser().parse_args(["diagnostics", "fetch-all"])
        args.resolved_output_path = str(output)
        dispatcher.dispatch_diagnostics(client, args, False, None)

    assert output.read_bytes() == PREVIOUS
    assert _checkpoint_timeline(checkpoint) == {ROUTER}
    assert _build_checkpoint_poll_metadata(output.name, tmp_path)["checkpoint_is_newer_than_final"]


@pytest.mark.parametrize("flags", [
    ["--no-multicast-hybrid"],
    ["--preset", "full"],
])
def test_topology_hybrid_is_off_when_opted_out_or_unsupported(monkeypatch, tmp_path, flags):
    import otbr_restapi_topology as topology

    client, calls, captured = _hybrid_client(monkeypatch, {}, [])
    monkeypatch.setattr(client, "list_devices", lambda **_kwargs: [
        {"id": ROUTER, "role": "router"}, {"id": MTD, "role": "child", "mode": MTD_MODE},
    ])
    monkeypatch.setattr(topology, "_write_topology_output", lambda *_args, **_kwargs: None)
    args = cli.build_parser().parse_args([
        "topology", "--skip-devices", "--skip-mesh-diagnostics", "--no-update-devices", *flags,
    ])
    args.td_data_dir = tmp_path

    topology.dispatch_topology(client, args, raw_arg=False)

    assert calls == ["unicast"]
    assert captured["multicast_coverage"] is None
    assert captured["clear_diagnostics"] is True


def test_topology_explicit_hybrid_rejects_custom_policy_before_io(monkeypatch, tmp_path):
    import otbr_restapi_topology as topology

    client, calls, _captured = _hybrid_client(monkeypatch, {}, [])
    args = cli.build_parser().parse_args([
        "topology", "--multicast-hybrid", "--preset", "full",
    ])
    args.td_data_dir = tmp_path

    with pytest.raises(rest.OTBRUsageError, match="multicast-hybrid"):
        topology.dispatch_topology(client, args, raw_arg=False)
    assert calls == []


@pytest.mark.parametrize("flags", [
    ["--no-multicast-hybrid"], ["--device-ids", ROUTER], ["--preset", "full"],
    ["--no-children-expand-by-rloc", "--destination-type", "mleid"],
])
def test_fetch_all_default_hybrid_is_off_for_opt_out_or_unsupported_options(monkeypatch, flags):
    client, calls, captured = _hybrid_client(monkeypatch, {}, [])
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--items-only", *flags])
    dispatcher.dispatch_diagnostics(client, args, False, None)
    assert calls == ["inventory", "unicast"]
    assert captured["multicast_coverage"] is None and captured["clear_diagnostics"] is True


def test_fetch_all_reads_prior_child_rloc_owners_from_saved_output(monkeypatch, tmp_path):
    client, _calls, captured = _hybrid_client(monkeypatch, {}, [])
    output = tmp_path / "fetch-all.json"
    output.write_text(json.dumps({"items": [
        {"extAddress": MTD, "rloc16": "0x0401"}, {"extAddress": ROUTER, "rloc16": "0x0400"},
        {"extAddress": FTD, "rloc16": "0x0402"}, {"extAddress": "17" * 8, "rloc16": "0x0402"},
    ]}))
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--no-multicast-hybrid"])
    args.resolved_output_path = str(output)
    dispatcher.dispatch_diagnostics(client, args, False, None)
    assert captured["prior_child_rloc_owners"] == {0x0401: MTD}  # routers and duplicates ignored


@pytest.mark.parametrize("prior, entry_mode, relocated", [
    ({0x0401: MTD}, MTD_MODE, True),
    ({}, MTD_MODE, False),
    ({0x0401: MTD}, FTD_MODE, False),  # mode must match the collected child
])
def test_failed_rloc_target_is_relocated_when_prior_child_was_collected_elsewhere(
    monkeypatch, prior, entry_mode, relocated,
):
    client = rest.OTBRRestApiClient(base_url="http://example.test")
    queried = []

    def collect(target, *_args, **_kwargs):
        queried.append(target.destination)
        record = client._rloc_target_record(target, status="failed", attempts=2,
                                            attemptedTypes=[], attemptErrors=[])
        return record, rest.OTBRActionFailedError("failed", "action", "failed")

    monkeypatch.setattr(client, "_collect_rloc_target", collect)
    router = {**RICH_ROUTER, "childTable": [{"childId": 1, "mode": entry_mode}]}
    outcome = client.fetch_all_devices_diagnostics(
        [{"id": ROUTER, "role": "router"}, {"id": MTD, "role": "child", "mode": MTD_MODE}],
        child_collection_policy="mode-aware", children_expand_by_rloc=True,
        multicast_coverage=rest.build_multicast_coverage([mc("A1", router), mc("L1", mtd(rloc="0x0801"))]),
        prior_child_rloc_owners=prior,
    )

    assert queried == ["000401"]  # the stale entry is still queried
    expansion = outcome["childrenExpansion"]
    target = expansion["results"][0]
    assert target["status"] == "failed" and target["attempts"] == 2
    if relocated:
        assert target["relocatedTo"] == {"extAddress": MTD, "rloc16": "0x0801"}
    else:
        assert "relocatedTo" not in target
    assert expansion["relocatedCount"] == int(relocated)
    assert expansion["partial"] is outcome["partial"] is (not relocated)
    assert outcome["diagnosticRecovery"]["effectiveStatus"] == ("partial" if not relocated else "completed")


@pytest.mark.parametrize("flags", [
    ["--no-children-expand-by-rloc", "--destination-type", "mleid"], ["--preset", "full"],
])
def test_hybrid_rejects_unsupported_policies_before_io(monkeypatch, flags):
    client, calls, _ = _hybrid_client(monkeypatch, {}, [])
    args = cli.build_parser().parse_args(["diagnostics", "fetch-all", "--multicast-hybrid", *flags])
    with pytest.raises(rest.OTBRUsageError, match="multicast-hybrid"):
        dispatcher.dispatch_diagnostics(client, args, False, None)
    assert calls == []
