"""Reading devices, links and counters from cached records."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from td_device_fields import normalize_input_record
from td_health_manifest import load_health_manifest
from td_health_processor import _normalize_samples
from td_health_roster import extract_roster_facts


def _dataset(*files):
    return replace(load_health_manifest().dataset("multi_source_unified"), files=files)


@pytest.mark.parametrize("field", ["children", "childTable", "routerNeighbors"])
@pytest.mark.parametrize(("preferred", "expected"), [
    ({}, 2), ({"value": None}, 2), ({"value": 0}, 0),
    ({"value": 1}, 1), ({"value": False}, None), ({"value": "invalid"}, None),
])
def test_relationship_projection_preserves_zero_and_preferred_evidence(field, preferred, expected):
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    dataset, payloads = _dataset(filename), {}
    child = {"extAddress": "2222222222222222", "linkQuality": 2,
             "linkQualityOut": 3, "q_msg": 2}
    if "value" in preferred:
        child.update(linkQualityIn=preferred["value"], queuedMessageCount=preferred["value"])
    payloads[filename] = [{"extAddress": "1111111111111111", field: [child]}]
    _, relationships, _ = _normalize_samples(dataset, payloads)
    sample = relationships[0]
    assert (sample.link_quality_in, sample.link_quality_out, sample.queued_message_count) == (
        expected, 3, expected,
    )
    child.pop("linkQuality", None)
    child.pop("q_msg", None)
    child.pop("linkQualityIn", None)
    child.pop("queuedMessageCount", None)
    _, relationships, _ = _normalize_samples(dataset, payloads)
    assert relationships[0].link_quality_in is None
    assert relationships[0].queued_message_count is None


def test_roster_extracts_only_explicit_valid_source_facts() -> None:
    manifest = load_health_manifest()
    filename = "td-otbr-restapi-devices-fetch.json"
    dataset = _dataset(filename)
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
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    facts = extract_roster_facts(
        {"extAddress": "8672766ae0578187", "leaderData": {"partitionId": value}},
        filename=filename, dataset=_dataset(filename),
        policy=manifest.roster_policy,
    )
    partition = next((json.loads(fact.value_json) for fact in facts
                      if fact.field_key == "leaderData.partitionId"), None)
    assert partition == expected


def test_check_normalizes_relationship_error_rates_by_file_source() -> None:
    payloads = {}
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

    _, relationships, _ = _normalize_samples(_dataset(*payloads), payloads)

    rates = {
        relationship.from_device_id: relationship.frame_error_rate
        for relationship in relationships
    }
    assert rates == {
        "extaddr:0000000000000001": 0.005,
        "extaddr:0000000000000003": 0.15,
        "extaddr:0000000000000005": 0.5,
    }


def test_matter_relationship_error_rates_are_percentages() -> None:
    filename = "td-ha-matter-ws-mesh-diagnostics-fetch-all.json"
    payloads = {filename: [{
        "extAddress": "0000000000000001",
        "routerNeighbors": [
            {"extAddress": "0000000000000002", "frameErrorRate": 35, "messageErrorRate": 1},
            {"extAddress": "0000000000000003", "frameErrorRate": 0, "messageErrorRate": None},
        ],
    }]}

    _, relationships, _ = _normalize_samples(_dataset(filename), payloads)

    assert {
        item.to_device_id: (item.frame_error_rate, item.message_error_rate)
        for item in relationships
    } == {
        "extaddr:0000000000000002": (0.35, 0.01),
        "extaddr:0000000000000003": (0.0, None),
    }


def test_timeout_is_attributed_by_rloc_when_the_record_has_no_address() -> None:
    filename = "td-otbr-cli-networkdiag-fetch-all.json"
    _, _, metrics = _normalize_samples(_dataset(filename), {filename: [
        {"extaddr": "86:72:76:6A:E0:57:81:87", "role": "router", "rloc16": "0x1000"},
        {"rloc16": "0x1000", "error": {"type": "ResponseTimeout"}},
    ]})
    assert [(metric.device_id, metric.metric) for metric in metrics] == [
        ("extaddr:8672766ae0578187", "diagnosticTimeout"),
    ]
