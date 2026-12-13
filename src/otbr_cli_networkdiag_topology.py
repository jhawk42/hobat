import argparse
import hashlib
import ipaddress
import os
import re
import json
import sys
import time
import logging

from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Sequence

from td_const import (
    EXTADDR_DEVICE_LABEL_MAP_FILENAME,
    OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME,
    OTBR_CLI_ROUTER_TABLE_FILENAME,
    TD_DATA_DIR_ARG_HELP,
    TD_THREAD_MULTICAST_ADDRESSES_LINK_LOCAL_ALL_FTDS_AND_MEDS,
    TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS,
)
import util_ot_ctl
import util_network
import otbr_cli_device
from otbr_cli_bbr import collect_primary_bbr_observation
from util_data import data_file_path, resolve_data_dir, save_json_atomic, create_checkpoint_filename
from util_data import (
    CollectionWriteOutcome,
    create_checkpoint_filename,
    parse_datadir_from_argv,
    save_checkpoint_json,
    save_final_json,
    save_json_atomic,
)
from td_json_key_normalizer import convert_keys_to_camel_case
from td_logging import log_event
from td_collection_outcomes import (
    CollectionAttempt, CollectionOutcome, Status, log_outcome_summary, summarize_outcomes,
)
from td_device_fields import (
    get_canonical_ext_address,
    get_canonical_rloc16,
    is_placeholder_ext_address,
    normalize_input_record,
)
from otbr_role_evidence import normalize_otbr_role_record
from extaddr_device_label_map import load_extaddr_device_label_map
from otbr_cli_router_table import fetch_and_parse_router_table

from otbr_cli_networkdiag_util import (
    TLV_VALUES_DETAILED,
    TLV_VALUES_MEDIUM,
    TLV_VALUES_BASIC_8,
    TLV_VALUES_CHILD_DETAILED,
    TLV_VALUES_CHILD_MEDIUM_MAC_MLE,
    TLV_VALUES_CHILD_MEDIUM_MAC,
    TLV_VALUES_CHILD_BASIC_8,
    fetch_ipv6_addresses,
    device_type_from_mode,
    reconcile_device_record,
    get_tlv_values_for_detail_level,
    summarize_tlv_request_values,
    summarize_tlv_response_values,
)
from otbr_cli_networkdiag_parsers import (
    build_unframed_tlv_response_observation,
    create_diagnostic_collection_context,
    parse_ipv6_address_list,
    parse_mode_flags,
    parse_child_table,
    parse_mac_counters,
    parse_mle_counters,
    parse_time_statistics,
    parse_eui64,
    parse_connectivity,
    parse_leader_data,
    parse_vendor_name,
    parse_vendor_model,
    parse_vendor_sw_version,
    parse_route_data,
    parse_multicast_diag_output,
    parse_network_diagnostic_response_frames,
    mark_diagnostic_request_sent,
    register_diagnostic_request,
)

from otbr_cli_meshdiag_topology import (
    get_meshdiag_topology
)

MULTICAST_NETWORK_ATTEMPT_LEVELS = (500, 480, 470, 460)
MULTICAST_NETWORK_HYBRID_ATTEMPT_LEVELS = (500, 470)
MULTICAST_NETWORK_HYBRID_FALLBACK_ATTEMPT_LEVELS = (480, 460)
MULTICAST_NODES_ATTEMPT_LEVELS = (485, 480, 460)


def fetch_network_diag_for_device(
    rloc16,
    rloc_prefix,
    extaddr_map=None,
    router_table_by_router_id=None,
    ipv6_addresses=None,
    tlv_detail_level=460,
    *,
    collection_context: dict | None = None,
    capture_stage: str = "direct-router",
    capture_attempt_index: int = 0,
):
    """
    Queries and parses network diagnostic data for a single router.

    Args:
        rloc16: RLOC16 value for the router (e.g., "0x0400")
        rloc_prefix: IPv6 prefix for building RLOC IPv6 address
        extaddr_map: Dictionary mapping extended addresses to node names
        router_table_by_router_id: Dictionary of router table entries by router ID
        ipv6_addresses: Dictionary of IPv6 addresses by RLOC

    Returns:
        Dictionary containing parsed diagnostic data for the router, or None if extaddr is not found
    """
    if extaddr_map is None:
        extaddr_map = {}
    if ipv6_addresses is None:
        ipv6_addresses = {}
    if collection_context is None:
        collection_context = create_diagnostic_collection_context()

    rloc_hex = util_network.strip_rloc16_hex_prefix(rloc16)
    ipv6_rloc_addr = util_network.build_rloc16_ipv6_address(
        rloc_prefix, rloc_hex
    )

    # Get TLV values for the requested detail level
    tlv_values = get_tlv_values_for_detail_level(tlv_detail_level)

    # Query router for diagnostic TLVs:
    # TLV 0: Ext Address, TLV 1: RLOC16, TLV 2: Mode, TLV 23: EUI64
    # TLV 8: IPv6 Address List, TLV 4: Connectivity, TLV 6: Leader Data
    # TLV 24: Thread Version, TLV 25: Vendor Name, TLV 26: Vendor Model
    # TLV 27: Vendor SW Version, TLV 28: Vendor App URL (Thread Stack Version)
    # TLV 5: Route64, TLV 16: Child Table, TLV 9: MAC Counters
    # TLV 34: MLE Counters, Time Statistics
    canonical_rloc16 = get_canonical_rloc16({"rloc16": rloc16})
    request_context = register_diagnostic_request(
        collection_context,
        capture_stage,
        ipv6_rloc_addr,
        capture_attempt_index,
        tlv_values,
        canonical_rloc16,
    )
    output = util_ot_ctl.exec_ot_ctl(
        f"networkdiagnostic get {ipv6_rloc_addr} {tlv_values}"
    )
    mark_diagnostic_request_sent(collection_context, request_context)
    logging.debug(
        f"Diagnostic for RLOC {rloc16} (IPv6: {ipv6_rloc_addr}):\n{output}\n")

    response_frames = parse_network_diagnostic_response_frames(output)
    unframed_observation = None
    if collection_context is not None and request_context is not None and not response_frames:
        unframed_observation = build_unframed_tlv_response_observation(
            output if isinstance(output, str) else "",
            collection_context,
            request_context,
            capture_stage,
            ipv6_rloc_addr,
            capture_attempt_index,
        )

    parsed_responses = parse_multicast_diag_output(
        output if isinstance(output, str) else "",
        extaddr_map,
        collection_context=collection_context,
        request_context=request_context,
        capture_stage=capture_stage,
        capture_target=ipv6_rloc_addr,
        capture_attempt_index=capture_attempt_index,
    )
    if collection_context is not None:
        collection_context.setdefault("parsed_records", []).extend(
            deepcopy(list(parsed_responses.values()))
        )

    if response_frames:
        expected_rloc16 = canonical_rloc16
        matching_records = [
            record
            for record in parsed_responses.values()
            if _ipv6_addresses_equal(record.get("responder_ipv6"), ipv6_rloc_addr)
        ]
        target_frame_seen = any(
            _ipv6_addresses_equal(frame.get("responder_ipv6"), ipv6_rloc_addr)
            for frame in response_frames
        )
        if not matching_records:
            if not target_frame_seen and collection_context is not None and request_context is not None:
                from otbr_cli_networkdiag_parsers import build_tlv_response_observation

                build_tlv_response_observation(
                    None,
                    {"status": "valid", "received_type_ids": []},
                    {},
                    collection_context,
                    request_context,
                    capture_stage,
                    ipv6_rloc_addr,
                    capture_attempt_index,
                    None,
                    no_response=True,
                )
            return None

        network_topology_node = matching_records[-1]
        _refresh_record_tlv_summaries(network_topology_node, collection_context)
        histories = network_topology_node.get("tlv_response_history", [])
        has_valid_ipv6_tlv = any(
            8 in observation.get("received_type_ids", [])
            and 8 not in observation.get("malformed_type_ids", [])
            and observation.get("parse_status") in ("valid", "valid-with-malformed-tlvs")
            for observation in histories
        )
        if not network_topology_node.get("ipv6_addrs") and not has_valid_ipv6_tlv:
            network_topology_node["ipv6_addrs"] = ipv6_addresses.get(rloc16, [])
        _enrich_device_route_data_with_router_info(
            network_topology_node, router_table_by_router_id
        )
        return network_topology_node

    # Extract Ext Address (TLV 0) from formatted output when no raw envelope exists.
    extaddr_match = re.search(r"Ext Address: ([0-9a-fA-F]{16})", output)

    # If extaddr is not found, return None (caller will handle with default values)
    if not extaddr_match:
        return None

    # Try resolve device_label from extaddr_map, if not found use "found-{rloc16}".
    device_label = extaddr_map.get(extaddr_match.group(1))
    if not device_label:
        device_label = f"found-{rloc16}"

    # Extract Rloc16 (TLV 1)
    rloc16_match = re.search(r"Rloc16: (0x[0-9a-fA-F]{4})", output)

    # Extract Thread Stack Version (TLV 28)
    thread_version = re.search(r"Thread Stack Version: (.+?)(?:\n|$)", output)

    # Parse detailed structures
    mode_flags = parse_mode_flags(output)
    ipv6_list = parse_ipv6_address_list(output)
    eui64 = parse_eui64(output)
    connectivity = parse_connectivity(output)
    leader_data = parse_leader_data(output)
    vendor_name = parse_vendor_name(output)
    vendor_model = parse_vendor_model(output)
    vendor_sw_version = parse_vendor_sw_version(output)
    route = parse_route_data(output)
    children = parse_child_table(output, rloc16)
    mac_counters = parse_mac_counters(output)
    mle_counters = parse_mle_counters(output)
    time_stats = parse_time_statistics(output)

    network_topology_node = {
        "extaddr": extaddr_match.group(1) if extaddr_match else "Unknown",
        "rloc16": rloc16_match.group(1) if rloc16_match else rloc16,
        "device_label": device_label,
        "eui64": eui64,
        "thread_stack_version": thread_version.group(1).strip()
        if thread_version
        else "Unknown",
        "mode": mode_flags,
        "ipv6_addrs": ipv6_list if ipv6_list else ipv6_addresses.get(rloc16, []),
        "connectivity": connectivity,
        "leader_data": leader_data,
        "vendor_name": vendor_name,
        "vendor_model": vendor_model,
        "vendor_sw_version": vendor_sw_version,
        "route": route,
        "children": children,
        "mac_counters": mac_counters,
        "mle_counters": mle_counters,
        "time_statistics": time_stats,
    }
    if unframed_observation is not None:
        network_topology_node["tlv_response_history"] = [unframed_observation]
    _refresh_record_tlv_summaries(network_topology_node, collection_context)

   # Enrich device_record routes with router rloc
    _enrich_device_route_data_with_router_info(
        network_topology_node, router_table_by_router_id
    )

    return network_topology_node


def _ipv6_addresses_equal(left: object, right: object) -> bool:
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    try:
        return ipaddress.IPv6Address(left) == ipaddress.IPv6Address(right)
    except ValueError:
        return False


def _attach_router_id(record: dict, router_table_by_router_id: dict | None) -> None:
    if not router_table_by_router_id:
        return
    rloc16 = get_canonical_rloc16(record)
    if not rloc16:
        return
    for router in router_table_by_router_id.values():
        if isinstance(router, dict) and get_canonical_rloc16(router) == rloc16:
            record["router_id"] = router.get("router_id")
            return


def _mark_primary_bbr(record: dict, primary_bbr_observation: dict | None) -> None:
    server16 = primary_bbr_observation.get("primary", {}).get("server16") if primary_bbr_observation else None
    if server16 and get_canonical_rloc16(record) == server16:
        record["is_primary_bbr"] = True
        record["primary_bbr_evidence"] = "otbr-cli-bbr-server16-match"


def _collect_primary_bbr_observation() -> dict | None:
    try:
        return collect_primary_bbr_observation()
    except Exception as exc:
        logging.warning("Unable to collect Primary BBR observation: %s", exc)
        return None


def _merge_tlv_response_history(record: dict, observations: list[dict]) -> None:
    existing = record.get(
        "tlv_response_history", record.get("tlvResponseHistory", [])
    )
    if not isinstance(existing, list):
        existing = []
    merged = []
    positions = {}
    for observation in [*existing, *observations]:
        if not isinstance(observation, dict):
            continue
        identity = observation.get("observation_id", observation.get("observationId"))
        if identity is not None:
            if identity in positions:
                merged[positions[identity]] = observation
                continue
            positions[identity] = len(merged)
        merged.append(observation)
    if merged and all(
        isinstance(item.get("capture_sequence"), int)
        for item in merged
    ):
        merged.sort(key=lambda item: item["capture_sequence"])
    if merged:
        record["tlv_response_history"] = merged


def _refresh_record_tlv_summaries(
    record: dict,
    collection_context: dict | None,
) -> None:
    history = record.get(
        "tlv_response_history", record.get("tlvResponseHistory")
    )
    response_values = summarize_tlv_response_values(history)
    if response_values is not None or "tlv_response_values" in record:
        record["tlv_response_values"] = response_values
    if collection_context is None:
        return

    history_targets = set()
    if isinstance(history, list):
        for observation in history:
            if not isinstance(observation, dict):
                continue
            history_targets.add((
                observation.get("capture_stage", observation.get("captureStage")),
                observation.get("capture_target", observation.get("captureTarget")),
            ))

    rloc16 = get_canonical_rloc16(record)
    sent_request_ids = set(collection_context.get("sent_request_ids", []))
    relevant_requests = []
    for request in collection_context.get("request_attempts", []):
        if not isinstance(request, dict) or request.get("request_id") not in sent_request_ids:
            continue
        target_rloc16 = get_canonical_rloc16(
            {"rloc16": request.get("query_target_rloc16")}
        )
        request_stage = request.get("capture_stage")
        request_target = request.get("capture_target")
        mode = record.get("mode")
        always_on = isinstance(mode, dict) and mode.get("rx_on_when_idle") == 1
        generic_network_multicast = (
            request_stage == "multicast"
            and isinstance(request_target, str)
            and _ipv6_addresses_equal(
                request_target,
                TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS,
            )
            and always_on
        )
        is_targeted_request = bool(rloc16 and target_rloc16 == rloc16)
        is_multicast_history_request = (
            request.get("query_target_rloc16") is None
            and request.get("capture_stage") in {
                "multicast", "multicast-network", "multicast-neighbors", "multicast-nodes"
            }
            and (
                request_stage == "multicast-network"
                or generic_network_multicast
                or (
                    request_stage,
                    request_target,
                ) in history_targets
            )
        )
        if is_targeted_request or is_multicast_history_request:
            relevant_requests.append(request)
    request_values = summarize_tlv_request_values(relevant_requests)
    if request_values is not None or "tlv_request_values" in record:
        record["tlv_request_values"] = request_values


def _response_history_for_responder(
    collection_context: dict | None,
    responder_ipv6: object,
) -> list[dict]:
    if collection_context is None or not isinstance(responder_ipv6, str):
        return []
    return [
        observation
        for observation in collection_context.get("observations", [])
        if isinstance(observation, dict)
        and _ipv6_addresses_equal(observation.get("responder_ipv6"), responder_ipv6)
    ]


def _history_for_query_target(
    collection_context: dict | None,
    capture_stage: str | Sequence[str],
    rloc16: str,
    target_address: str | None = None,
) -> list[dict]:
    if collection_context is None:
        return []
    canonical_rloc16 = get_canonical_rloc16({"rloc16": rloc16})
    stages = {capture_stage} if isinstance(capture_stage, str) else set(capture_stage)
    return [
        observation
        for observation in collection_context.get("observations", [])
        if isinstance(observation, dict)
        and observation.get("capture_stage") in stages
        and observation.get("query_target_rloc16") == canonical_rloc16
        and (
            observation.get("parse_status") == "no-response"
            or (
                target_address is not None
                and _ipv6_addresses_equal(
                    observation.get("responder_ipv6"), target_address
                )
            )
        )
    ]


def _refresh_response_histories(
    records: dict | Sequence[dict],
    collection_context: dict | None,
) -> bool:
    if collection_context is None:
        return False
    observations_by_id = {
        observation.get("observation_id"): observation
        for observation in collection_context.get("observations", [])
        if isinstance(observation, dict) and observation.get("observation_id")
    }
    observations_by_extaddr: dict[str, list[dict]] = {}
    for parsed_record in collection_context.get("parsed_records", []):
        if not isinstance(parsed_record, dict):
            continue
        extaddr = get_canonical_ext_address(parsed_record)
        if not extaddr:
            continue
        for observation in parsed_record.get("tlv_response_history", []):
            if not isinstance(observation, dict):
                continue
            identity = observation.get("observation_id", observation.get("observationId"))
            latest = observations_by_id.get(identity)
            if latest is not None:
                observations_by_extaddr.setdefault(extaddr, []).append(latest)

    changed = False
    record_values = records.values() if isinstance(records, dict) else records
    for record in record_values:
        if not isinstance(record, dict):
            continue
        extaddr = get_canonical_ext_address(record)
        observations = observations_by_extaddr.get(extaddr, []) if extaddr else []
        old_history = deepcopy(record.get("tlv_response_history", []))
        _merge_tlv_response_history(record, observations)
        changed |= record.get("tlv_response_history", []) != old_history
        old_summaries = (
            record.get("tlv_request_values"),
            record.get("tlv_response_values"),
        )
        _refresh_record_tlv_summaries(record, collection_context)
        changed |= old_summaries != (
            record.get("tlv_request_values"),
            record.get("tlv_response_values"),
        )
    return changed


def _multicast_by_rloc(records: Iterable[dict]) -> dict:
    return {record.get("rloc16", "Unknown"): record for record in records}


def fetch_network_diag_multicast(
    multicast_addr: str,
    extaddr_map: dict | None = None,
    thread_network_info: dict | None = None,
    router_table_by_router_id: dict | None = None,
    primary_bbr_observation: dict | None = None,
    checkpoint_filepath: str | None = None,
    collection_context: dict | None = None,
    capture_stage: str = "multicast",
    attempt_levels: Sequence[int] = MULTICAST_NETWORK_ATTEMPT_LEVELS,
    snapshot_metadata: dict | None = None,
    on_attempt: Callable[[list[dict]], None] | None = None,
) -> dict:
    """
    Queries network diagnostic data via multicast with retry and merge strategy.

    Sends networkdiagnostic queries to all devices on a multicast address (ff03::1 for
    all mesh devices or ff02::1 for immediate neighbors). Retries with progressively
    simpler TLV sets to maximize device responses, merging results to get the most
    complete information across all retries.

    Args:
        multicast_addr: Multicast address to target ("ff03::1" or "ff02::1")
        extaddr_map: Optional dict mapping extended addresses to device labels
        thread_network_info: Optional dict with network info (contains OMR prefix)
        router_table_by_router_id: Optional dict mapping router IDs to router info
        checkpoint_filepath: Optional path to checkpoint file for saving intermediate results (default: None)
        on_attempt: Optional callback receiving consolidated responders before RLOC16 rekeying

    Returns:
        Dict keyed by rloc16, with device records as values (same format as
        fetch_network_diag_topology output). Each record includes consolidated
        data from all retry attempts.
    """
    if extaddr_map is None:
        extaddr_map = {}
    if collection_context is None:
        collection_context = create_diagnostic_collection_context()

    # Get OMR prefix from thread_network_info
    omr_ipv6addr_prefix = util_network.resolve_omr_network(thread_network_info)

    # Get meshlocal prefix from thread_network_info
    meshlocal_prefix = (
        thread_network_info["prefix_meshlocal_ipv6addr_prefix"]
        if thread_network_info and "prefix_meshlocal_ipv6addr_prefix" in thread_network_info
        else None
    )

    attempts_max = len(attempt_levels)
    delay_start = 0.1  # between retries 0.10 0.20 0.50 1.0 1.5 1.75 2.0 seconds
    consolidated = {}  # Keyed by extaddr during collection
    # Pre-register the full schedule so correlation sees all competing TLV sets.
    request_contexts = [
        register_diagnostic_request(
            collection_context,
            capture_stage,
            multicast_addr,
            attempt_idx,
            get_tlv_values_for_detail_level(tlv_detail_level),
        )
        for attempt_idx, tlv_detail_level in enumerate(attempt_levels)
    ]

    # Retry loop with progressively simpler TLV sets
    for attempt_idx, tlv_detail_level in enumerate(attempt_levels):
        # Get TLV values for current detail level
        tlv_values = get_tlv_values_for_detail_level(tlv_detail_level)
        request_context = request_contexts[attempt_idx]

        logging.info(
            f"Multicast attempt {attempt_idx + 1}/{attempts_max} to {multicast_addr} "
            f"(TLV level {tlv_detail_level}): {tlv_values}"
        )

        # Execute multicast query
        output = util_ot_ctl.exec_ot_ctl(
            f"networkdiagnostic get {multicast_addr} {tlv_values}"
        )
        mark_diagnostic_request_sent(collection_context, request_context)
        logging.debug(
            f"[DEBUG] Multicast output (attempt {attempt_idx + 1}):\n{output}\n")

        # Parse multicast output
        parsed = parse_multicast_diag_output(
            output,
            extaddr_map,
            collection_context=collection_context,
            request_context=request_context,
            capture_stage=capture_stage,
            capture_target=multicast_addr,
            capture_attempt_index=attempt_idx,
        )
        collection_context.setdefault("parsed_records", []).extend(
            deepcopy(list(parsed.values()))
        )

        # Merge results into consolidated dict (keyed by extaddr)
        for device_record in parsed.values():
            extaddr = device_record["extaddr"]

            _attach_router_id(device_record, router_table_by_router_id)
            _mark_primary_bbr(device_record, primary_bbr_observation)

            # Enrich device record with role classification and prefix-based flags
            _enrich_device_role_and_prefix_flags(
                device_record, meshlocal_prefix, omr_ipv6addr_prefix
            )

            # Enrich device_record routes with router rloc
            _enrich_device_route_data_with_router_info(
                device_record, router_table_by_router_id
            )

            # Add OMR IPv6 address if prefix available
            if omr_ipv6addr_prefix:
                if device_record["omr_ipv6_addr"] == None:
                    device_record["omr_ipv6_addr"] = util_network.find_omr_address_in_list(
                        device_record.get(
                            "ipv6_addrs", []), omr_ipv6addr_prefix
                    )
            else:
                device_record["omr_ipv6_addr"] = None

            _refresh_record_tlv_summaries(device_record, collection_context)
            if extaddr in consolidated:
                reconcile_device_record(consolidated[extaddr], device_record)
            else:
                consolidated[extaddr] = device_record

        _refresh_response_histories(consolidated.values(), collection_context)

        logging.info(
            f"Multicast attempt {attempt_idx + 1}: {len(parsed)} responses, "
            f"{len(consolidated)} unique devices so far"
        )
        log_event(
            "multicast_attempt", source="otbr-cli",
            command=f"networkdiag {capture_stage}", stage="multicast",
            attempt=attempt_idx + 1, attempts=attempts_max,
            tlv_level=tlv_detail_level, tlvs=tlv_values,
            responses=len(parsed), unique_devices=len(consolidated),
        )

        # Save checkpoint if filepath provided
        if checkpoint_filepath:
            save_topology_to_json_file(
                _multicast_by_rloc(consolidated.values()),
                checkpoint_filepath,
                checkpoint=True,
                include_otbr_role_evidence=capture_stage == "multicast-network",
                stage="multicast",
                snapshot_metadata=snapshot_metadata,
            )
        if on_attempt is not None:
            on_attempt(list(consolidated.values()))

        # Sleep before next retry (but not after the last retry)
        if attempt_idx < attempts_max - 1:
            r_delay = delay_start
            time.sleep(r_delay)

    result = _multicast_by_rloc(consolidated.values())

    logging.info(
        f"Multicast consolidation complete: {len(result)} devices (keyed by rloc16)"
    )
    return result


def fetch_network_diag_topology_multicast_network(
    extaddr_map: dict | None = None,
    thread_network_info: dict | None = None,
    router_table_by_router_id: dict | None = None,
    primary_bbr_observation: dict | None = None,
    checkpoint_filepath: str | None = None,
    final_output_path: str | None = None,
    collection_context: dict | None = None,
    attempt_levels: Sequence[int] = MULTICAST_NETWORK_ATTEMPT_LEVELS,
    on_attempt: Callable[[list[dict]], None] | None = None,
) -> dict:
    """
    Queries network diagnostic data via multicast to all Thread devices in the mesh (ff03::1).

    This is a thin wrapper around fetch_network_diag_multicast() that targets the
    all-thread-devices multicast address, allowing discovery of the entire mesh network.

    Args:
        extaddr_map: Optional dict mapping extended addresses to device labels
        thread_network_info: Optional dict with network info (contains OMR prefix)

    Returns:
        Dict keyed by rloc16 with device records from all mesh devices
    """
    if primary_bbr_observation is None:
        primary_bbr_observation = _collect_primary_bbr_observation()
    result = fetch_network_diag_multicast(
        multicast_addr=TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS,  # "ff03::1"
        extaddr_map=extaddr_map,
        thread_network_info=thread_network_info,
        router_table_by_router_id=router_table_by_router_id,
        primary_bbr_observation=primary_bbr_observation,
        checkpoint_filepath=checkpoint_filepath,
        collection_context=collection_context,
        capture_stage="multicast-network",
        attempt_levels=attempt_levels,
        on_attempt=on_attempt,
    )
    if checkpoint_filepath is not None:
        save_topology_to_json_file(
            result,
            checkpoint_filepath,
            checkpoint=True,
            include_otbr_role_evidence=True,
            stage="multicast",
        )
    if final_output_path is not None:
        save_topology_to_json_file(
            result, final_output_path, include_otbr_role_evidence=True
        )
    else:
        log_event(
            "collector_summary", source="otbr-cli",
            command="networkdiag multicast-network", stage="final",
            records=len(result), final="not_requested",
        )
    return result


def fetch_network_diag_topology_multicast_neighbors(
    extaddr_map: dict | None = None,
    thread_network_info: dict | None = None,
    router_table_by_router_id: dict | None = None,
    primary_bbr_observation: dict | None = None,
    checkpoint_filepath: str | None = None,
    final_output_path: str | None = None,
    collection_context: dict | None = None,
) -> dict:
    """
    Queries network diagnostic data via multicast to immediate one-hop neighbors (ff02::1).

    This is a thin wrapper around fetch_network_diag_multicast() that targets the
    link-local multicast address, allowing discovery of only immediate neighbors
    reachable in one hop from the querying device.

    Args:
        extaddr_map: Optional dict mapping extended addresses to device labels
        thread_network_info: Optional dict with network info (contains OMR prefix)
        router_table_by_router_id: Optional dict mapping router IDs to router table entries
        checkpoint_filepath: Optional path to checkpoint file for saving intermediate results (default: None)
    Returns:
        Dict keyed by rloc16 with device records from immediate one-hop neighbors
    """
    if primary_bbr_observation is None:
        primary_bbr_observation = _collect_primary_bbr_observation()
    result = fetch_network_diag_multicast(
        multicast_addr=TD_THREAD_MULTICAST_ADDRESSES_LINK_LOCAL_ALL_FTDS_AND_MEDS,  # "ff02::1"
        extaddr_map=extaddr_map,
        thread_network_info=thread_network_info,
        router_table_by_router_id=router_table_by_router_id,
        primary_bbr_observation=primary_bbr_observation,
        checkpoint_filepath=checkpoint_filepath,
        collection_context=collection_context,
        capture_stage="multicast-neighbors",
    )
    if checkpoint_filepath is not None:
        save_topology_to_json_file(
            result, checkpoint_filepath, checkpoint=True, stage="multicast"
        )
    if final_output_path is not None:
        save_topology_to_json_file(result, final_output_path)
    else:
        log_event(
            "collector_summary", source="otbr-cli",
            command="networkdiag multicast-neighbors", stage="final",
            records=len(result), final="not_requested",
        )
    return result


def _resolve_multicast_nodes_group(info: dict) -> str:
    started = time.monotonic()
    command = "networkdiag multicast-nodes"
    log_event("step_start", source="otbr-cli", command=command,
              stage="preflight", step="resolve-group", current=1, total=1)
    try:
        group = util_network.resolve_all_thread_nodes_group(info)
    except util_network.PrefixFetchError as exc:
        log_event("step_end", source="otbr-cli", command=command,
                  stage="preflight", step="resolve-group", current=1, total=1,
                  state="raised", elapsed_s=time.monotonic() - started,
                  reason_code=exc.reason_code, error_type=type(exc).__name__)
        raise
    log_event("step_end", source="otbr-cli", command=command,
              stage="preflight", step="resolve-group", current=1, total=1,
              state="returned", elapsed_s=time.monotonic() - started, group=group)
    return group


def fetch_network_diag_topology_multicast_nodes(
    extaddr_map: dict | None = None,
    thread_network_info: dict | None = None,
    router_table_by_router_id: dict | None = None,
    primary_bbr_observation: dict | None = None,
    checkpoint_filepath: str | None = None,
    final_output_path: str | None = None,
    collection_context: dict | None = None,
) -> dict:
    """Collect observed responders from the verified All Thread Nodes group."""
    info = thread_network_info if thread_network_info is not None else {}
    group = _resolve_multicast_nodes_group(info)
    return _collect_multicast_nodes(
        group, info, extaddr_map, router_table_by_router_id, primary_bbr_observation,
        checkpoint_filepath, final_output_path, collection_context,
    )


def _collect_multicast_nodes(
    group: str,
    info: dict,
    extaddr_map: dict | None,
    router_table_by_router_id: dict | None,
    primary_bbr_observation: dict | None,
    checkpoint_filepath: str | None,
    final_output_path: str | None,
    collection_context: dict | None,
    on_attempt: Callable[[list[dict]], None] | None = None,
) -> dict:
    metadata = {
        "multicastGroup": group,
        "groupKind": "all-thread-nodes",
        "meshLocalPrefix": str(ipaddress.IPv6Network(info["prefix_meshlocal"])),
        "tlvLadder": [get_tlv_values_for_detail_level(level) for level in MULTICAST_NODES_ATTEMPT_LEVELS],
        "coverage": "observed-responders-only",
    }
    if primary_bbr_observation is None:
        primary_bbr_observation = _collect_primary_bbr_observation()
    result = fetch_network_diag_multicast(
        multicast_addr=group,
        extaddr_map=extaddr_map,
        thread_network_info=info,
        router_table_by_router_id=router_table_by_router_id,
        primary_bbr_observation=primary_bbr_observation,
        checkpoint_filepath=checkpoint_filepath,
        collection_context=collection_context,
        capture_stage="multicast-nodes",
        attempt_levels=MULTICAST_NODES_ATTEMPT_LEVELS,
        snapshot_metadata=metadata,
        on_attempt=on_attempt,
    )
    if final_output_path is not None:
        save_topology_to_json_file(
            result, final_output_path, snapshot_metadata=metadata,
        )
    else:
        log_event("collector_summary", source="otbr-cli", command="networkdiag multicast-nodes",
                  stage="final", records=len(result), final="not_requested")
    return result


# ---------------------------------------------------------------------------
# Internal Helper Functions
# ---------------------------------------------------------------------------

def _build_unknown_device_record(
    rloc16: str,
    role: str,
    ipv6_addresses: dict,
    omr_ipv6addr_prefix: str | None,
    meshlocal_prefix: str | None,
) -> dict:
    """
    Constructs a fallback device record for unresponsive nodes.

    Used when a device fails to respond to network diagnostic queries after retry
    attempts. Provides a minimal record with placeholder values and available IPv6
    information to maintain topology completeness.

    Args:
        rloc16: RLOC16 of the unresponsive device (e.g., "0x5000")
        role: Device role ("router" or "child") to determine record structure
        ipv6_addresses: Dict mapping rloc16 to list of IPv6 addresses
        omr_ipv6addr_prefix: OMR prefix for finding off-mesh-routable addresses (optional)
        meshlocal_prefix: Mesh-local prefix for detecting border routers (optional)

    Returns:
        Dictionary with fallback device record structure. For routers, includes
        border router detection. For children, includes empty counters.
    """
    ipv6_addrs = ipv6_addresses.get(rloc16, [])

    # Find OMR address if prefix available
    omr_ipv6_addr = (
        util_network.find_omr_address_in_list(ipv6_addrs, omr_ipv6addr_prefix)
        if omr_ipv6addr_prefix
        else None
    )

    # Base record structure (common to both routers and children)
    placeholder = f"found-{rloc16}" if role == "child" else f"Offline-{rloc16}"
    record = {
        "extaddr": placeholder,
        "rloc16": rloc16,
        "device_label": placeholder,
        "mode": {},
        "ipv6_addrs": ipv6_addrs,
        "omr_ipv6_addr": omr_ipv6_addr,
    }

    # Defaults for last attempt response and TLV detail level
    record["last_attempt_responded"] = -1
    record["last_attempt_tlv_detail_level"] = -1

    if role == "router":
        # Router-specific fields: type/br based on IPv6 addresses
        record["is_router"] = True
        record["type"] = "router"
        record["role"] = "router"

        if meshlocal_prefix:
            is_border_router = util_network.is_border_router_from_ipv6_addrs(
                ipv6_addrs, meshlocal_prefix
            )
            if is_border_router:
                record["is_border_router"] = is_border_router
                record["type"] = "border router"
                record["role"] = "border router"

        record["children"] = []
        record["mac_counters"] = {}
        record["mle_counters"] = {}
        record["time_statistics"] = {}

    elif role == "child":
        # Child-specific fields: type fixed, no br detection, empty counters
        record["type"] = "child"
        record["role"] = "child"
        record["mac_counters"] = {}
        record["mle_counters"] = {}
        record["time_statistics"] = {}

    return record


def _enrich_device_role_and_prefix_flags(
    record: dict,
    meshlocal_prefix: str | None,
    omr_ipv6addr_prefix: str | None,
) -> None:
    """
    Enriches a device record with role classification and prefix-based flags.

    Analyzes IPv6 addresses to determine device type (Router or Border Router)
    and adds OMR IPv6 address field if available. Mutates the record in place.

    Args:
        record: Device record dict to enrich (mutated in place)
        meshlocal_prefix: Mesh-local prefix for detecting border routers (optional)
        omr_ipv6addr_prefix: OMR prefix for finding off-mesh-routable addresses (optional)

    Side Effects:
        Adds/updates the following fields in record:
        - "type": "border router" or "router"
        - "br": True/False/None (border router flag)
        - "omr_ipv6_addr": OMR address string or None
    """

    # Add OMR IPv6 address if prefix available
    if omr_ipv6addr_prefix:
        ipv6_addrs = record.get("ipv6_addrs", [])
        # Ensure ipv6_addrs is a list
        if not isinstance(ipv6_addrs, list):
            logging.warning(
                f"ipv6_addrs for device {record.get('rloc16', 'Unknown')} is not a list: {type(ipv6_addrs)}. Converting to list.")
            ipv6_addrs = [ipv6_addrs] if ipv6_addrs else []
            record["ipv6_addrs"] = ipv6_addrs

        record["omr_ipv6_addr"] = util_network.find_omr_address_in_list(
            ipv6_addrs, omr_ipv6addr_prefix
        )
    else:
        record["omr_ipv6_addr"] = None

    # Check if router or child based on rloc16
    is_router = util_network.is_router(record.get("rloc16", "Unknown"))
    if not is_router:
        record["type"] = "child"
        record["role"] = "child"
        return

    # If router
    if is_router:
        record["is_router"] = True
        record["type"] = "router"
        record["role"] = "router"

    # Check if device is a border router based on mesh-local prefix
    if meshlocal_prefix:
        ipv6_addrs = record.get("ipv6_addrs", [])
        # Ensure ipv6_addrs is a list
        if not isinstance(ipv6_addrs, list):
            logging.warning(
                f"ipv6_addrs for device {record.get('rloc16', 'Unknown')} is not a list when checking border router: {type(ipv6_addrs)}. Converting to list.")
            ipv6_addrs = [ipv6_addrs] if ipv6_addrs else []
            record["ipv6_addrs"] = ipv6_addrs

        is_border_router = util_network.is_border_router_from_ipv6_addrs(
            ipv6_addrs, meshlocal_prefix
        )
        if is_border_router:
            record["is_border_router"] = True
            record["type"] = "border router"
            record["role"] = "border router"


def _enrich_device_route_data_with_router_info(
    record: dict,
    router_table_by_router_id: dict | None,
) -> None:
    """
    Enrich device record route [] of routes, enriching the items in the array by looking up their router_id in the router_table_data and adding the corresponding rloc16 to each route entry. 
    This way we can have more complete information about the routes in the topology map, including the rloc16 of the next hops for each route, which can be useful for understanding the network topology and routing paths. 

    Enriches the route data in a device record with router information from the router table.

    For each route entry in the device's route_data, looks up the corresponding router_id
    in the router_table_data to find the rloc16 and adds it to the route entry. Mutates
    the record in place.

    Args:
        record: Device record dict containing "route" field to enrich (mutated in place)
        router_table_by_router_id: Optional dict of router entries keyed by "router_id", 
                                    each containing "rloc16". If None, no enrichment is performed.

    Side Effects:
        Updates each route entry in record["route"]["route_data"] by adding an "rloc16" field 
        based on matching "router_id" from router_table_by_router_id
    """
    # Early return if no router table provided
    if not router_table_by_router_id:
        return

    # route has structure: {"id_sequence": int, "route_data": [...]}
    route_dict = record.get("route")
    if not route_dict or not isinstance(route_dict, dict):
        return

    # Get the nested array of routes
    route_data_array = route_dict.get("route_data")
    if not route_data_array or not isinstance(route_data_array, list):
        return

    for route in route_data_array:
        route_id = route.get("route_id")
        if route_id is not None:
            # Look up rloc16 for this router_id in the router_table_by_router_id
            matching_router = router_table_by_router_id.get(route_id)
            if matching_router and isinstance(matching_router, dict) and matching_router.get("rloc16"):
                route["rloc16"] = matching_router["rloc16"]
            else:
                route["rloc16"] = "Unknown"


def _upsert_device_record(
    records_by_rloc: dict,
    incoming_record: dict,
    extaddr_to_rloc: dict,
) -> None:
    """
    Adds or merges a device record into the topology map.

    Implements the "upsert" pattern: if a record already exists for this rloc16,
    merge the new data into it; otherwise, add the new record. This is commonly
    used when combining multicast and direct query results.

    Handles RLOC16 changes: if the same EXTADDR appears with a different RLOC16,
    removes the old entry and adds with the new RLOC16 key. This prevents
    duplicates when devices change roles during topology polling.

    Args:
        records_by_rloc: Dict keyed by rloc16 containing existing device records (mutated)
        incoming_record: New device record to add or merge
        extaddr_to_rloc: Dict mapping extaddr to current rloc16 for duplicate detection (mutated)

    Side Effects:
        Mutates records_by_rloc by either:
        - Adding incoming_record as a new entry, or
        - Merging incoming_record into an existing entry via reconcile_device_record()
        - Removing old rloc16 key and adding new one if extaddr matches but rloc16 changed
        Mutates extaddr_to_rloc to track current rloc16 for each extaddr
    """
    rloc16 = incoming_record.get("rloc16")
    extaddr = incoming_record.get("extaddr")

    if not rloc16:
        return

    # Placeholder identities must not participate in EXTADDR move detection.
    if extaddr and not is_placeholder_ext_address(extaddr):
        # Check if this extaddr already exists with a different rloc16
        existing_rloc16 = extaddr_to_rloc.get(extaddr)

        if existing_rloc16 and existing_rloc16 != rloc16:
            # Same device, different RLOC16 (role change during polling)
            # Remove old entry and merge data into new entry
            logging.info(
                f"Device {extaddr} changed RLOC16 from {existing_rloc16} to {rloc16} "
                f"(role change detected). Removing old entry and updating with new RLOC16."
            )
            old_record = records_by_rloc.pop(existing_rloc16, None)
            if old_record:
                # Merge old data into incoming record to preserve any data collected earlier
                reconcile_device_record(incoming_record, old_record)

            # Update extaddr mapping
            extaddr_to_rloc[extaddr] = rloc16
            records_by_rloc[rloc16] = incoming_record
            return

        # Track this extaddr -> rloc16 mapping
        extaddr_to_rloc[extaddr] = rloc16

    if rloc16 in records_by_rloc:
        # Merge new data into existing record
        reconcile_device_record(records_by_rloc[rloc16], incoming_record)
    else:
        # Add new record
        records_by_rloc[rloc16] = incoming_record


def fetch_network_diag_topology_router_table(
    extaddr_map: dict,
    network_topology_map: dict,
    extaddr_to_rloc: dict,
    checkpoint_filepath: str | None,
    final_output_path: str | os.PathLike | None = None,
) -> tuple[list, list, dict]:
    """Fetches router table data and merges router records into topology map.

    The nested router-table collector atomically persists its standalone result
    before this stage consumes and returns that collection when final_output_path
    is supplied.

    Returns:
        Tuple of (router_table_data, router_rlocs, router_table_by_router_id)
    """
    router_table_data = fetch_and_parse_router_table(
        extaddr_map,
        output_path=final_output_path,
    )
    if router_table_data is None:
        logging.warning("Router table is None. No routers found.")
        return [], [], {}

    network_topology_map_routers = {}

    logging.info(f"Router table has {len(router_table_data)} entries")

    # Extract RLOC16 values for all routers in the router table
    router_rlocs = []
    for router in router_table_data:
        if not isinstance(router, dict):
            logging.warning(
                f"Router in router_table_data is not a dict: {type(router)}, value: {router}. Skipping."
            )
            continue
        rloc16 = router.get("rloc16")
        if rloc16:
            router_rlocs.append(rloc16)

    # Build a dict of router_table_data indexed by router_id
    router_table_by_router_id = {}
    for router in router_table_data:
        if not isinstance(router, dict):
            continue
        router_id = router.get("router_id")
        if router_id is not None:
            router_table_by_router_id[router_id] = router

    # Conform router table data into topology records
    for router in router_table_data:
        if not isinstance(router, dict):
            continue
        extaddr = router.get("extaddr")
        rloc16 = router.get("rloc16")
        if extaddr or rloc16:
            network_topology_map_routers[rloc16] = {
                "extaddr": extaddr,
                "rloc16": rloc16,
                "device_label": extaddr_map.get(router.get("extaddr"), f"found-{rloc16}"),
                "role": "router",
                "is_router": True,
                "router_id": router.get("router_id"),
                "next_hop": router.get("next_hop"),
                "path_cost": router.get("path_cost"),
                "lq_in": router.get("lq_in"),
                "lq_out": router.get("lq_out"),
                "age": router.get("age"),
                "link": router.get("link"),
            }

    # Merge router table records into main topology map, keyed by rloc16
    for _, device_record in network_topology_map_routers.items():
        _upsert_device_record(network_topology_map,
                              device_record, extaddr_to_rloc)

    logging.info(
        f"After merging router table data, topology map has {len(network_topology_map)} devices (keyed by rloc16)"
    )

    # Checkpoint to file
    save_topology_to_json_file(
        network_topology_map,
        checkpoint_filepath,
        checkpoint=True,
        include_otbr_role_evidence=True,
        stage="router-roster",
    )

    return router_table_data, router_rlocs, router_table_by_router_id


def fetch_network_diag_topology_meshdiag_topology(
    extaddr_map: dict,
    thread_network_info: dict | None,
    network_topology_map: dict,
    extaddr_to_rloc: dict,
    checkpoint_filepath: str | None,
    final_output_path: str | os.PathLike | None = None,
) -> list | None:
    """Fetches, atomically persists, and merges meshdiag topology data.

    Persistence is enabled only when final_output_path is supplied.
    """

    meshdiag_topology_data = get_meshdiag_topology(
        extaddr_map,
        thread_network_info,
        output_path=final_output_path,
    )

    if meshdiag_topology_data is not None:
        network_topology_map_meshdiag_routers = {}

        # Conform meshdiag topology data into the topology record
        for router in meshdiag_topology_data:
            extaddr = router.get("extaddr")
            rloc16 = router.get("rloc16")
            if extaddr or rloc16:
                # Ensure ipv6_addrs is a list, not a string
                ipv6_addrs = router.get("ipv6_addrs", [])
                if not isinstance(ipv6_addrs, list):
                    logging.warning(
                        f"meshdiag ipv6_addrs for {rloc16} is not a list: {type(ipv6_addrs)}. Converting."
                    )
                    ipv6_addrs = [ipv6_addrs] if ipv6_addrs else []

                # build record
                network_topology_map_meshdiag_routers[rloc16] = {
                    "extaddr": extaddr,
                    "rloc16": rloc16,
                    "device_label": extaddr_map.get(extaddr, f"found-{rloc16}"),
                    "thread_version": router.get("thread_version"),
                    "thread_version_decimal": router.get("thread_version_decimal"),
                    "role": "router",
                    "is_router": True,
                    "is_border_router": router.get("is_border_router"),
                    "br": router.get("br"),
                    "omr_ipv6_addr": router.get("omr_ipv6_addr"),
                    "mode": router.get("mode"),
                    "ipv6_addrs": ipv6_addrs,
                    "route": router.get("route", {}),
                    "children": router.get("children", []),
                }

        for _, device_record in network_topology_map_meshdiag_routers.items():
            _upsert_device_record(network_topology_map,
                                  device_record, extaddr_to_rloc)

        # Checkpoint to file
        save_topology_to_json_file(
            network_topology_map,
            checkpoint_filepath,
            checkpoint=True,
            include_otbr_role_evidence=True,
            stage="mesh-topology",
        )
    else:
        logging.warning(
            "Meshdiag topology data is None. No meshdiag data to merge.")

    return meshdiag_topology_data


def fetch_network_diag_topology_ipv6_addresses(
    meshdiag_topology_data: list | None,
) -> dict:
    """Builds IPv6 address map keyed by rloc16 for topology enrichment."""
    ipv6_addresses = {}
    if meshdiag_topology_data is not None:
        # Build a dict of IPv6 addresses by RLOC16 from meshdiag topology data
        for router in meshdiag_topology_data:
            rloc16 = router.get("rloc16")
            ipv6_addrs = router.get("ipv6_addrs", [])
            if rloc16:
                ipv6_addresses[rloc16] = ipv6_addrs
    else:
        logging.warning(
            "Meshdiag topology data is None. Cannot extract IPv6 addresses from meshdiag data."
        )
        ipv6_addresses = fetch_ipv6_addresses()
        ipv6_addresses = ipv6_addresses if ipv6_addresses else {}

    return ipv6_addresses


class _AggregateCheckpoint:
    def __init__(
        self, topology_map: dict, extaddr_to_rloc: dict,
        path: str | os.PathLike[str] | None, collection_context: dict | None,
    ) -> None:
        self.topology_map = topology_map
        self.extaddr_to_rloc = extaddr_to_rloc
        self.path = path
        self.collection_context = collection_context
        self._fingerprint: bytes | None = None
        self._addresses = self._known_addresses(topology_map)

    @staticmethod
    def _known_addresses(topology_map: dict) -> set[str]:
        return {
            address for record in topology_map.values()
            if (address := get_canonical_ext_address(record))
            and not is_placeholder_ext_address(address)
        }

    def save(self, stage: str) -> None:
        self._save(self.topology_map, stage)

    def overlay(self, records: list[dict], stage: str) -> None:
        if self.path is None:
            return
        topology_map = deepcopy(self.topology_map)
        extaddr_to_rloc = self.extaddr_to_rloc.copy()
        # Match the final collector's RLOC16 collision policy at every boundary.
        for record in _multicast_by_rloc(records).values():
            _upsert_device_record(topology_map, deepcopy(record), extaddr_to_rloc)
        _refresh_response_histories(topology_map, self.collection_context)
        self._save(topology_map, stage)

    def _save(self, topology_map: dict, stage: str) -> None:
        if self.path is None:
            return
        fingerprint: bytes | None = None

        def should_write(payload: list[dict]) -> bool:
            nonlocal fingerprint
            fingerprint = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).digest()
            return fingerprint != self._fingerprint

        if save_topology_to_json_file(
            topology_map, self.path, checkpoint=True,
            include_otbr_role_evidence=True, stage=stage,
            should_write_checkpoint=should_write,
        ):
            self._fingerprint = fingerprint
            addresses = self._known_addresses(topology_map)
            withdrawn = self._addresses - addresses
            if withdrawn:
                log_event(
                    "checkpoint", source="otbr-cli", command="networkdiag fetch-all",
                    stage=stage, output=str(self.path), records=len(withdrawn),
                    disposition="withdrawn",
                )
            self._addresses = addresses


def fetch_network_diag_topology_multicast(
    extaddr_map: dict,
    thread_network_info: dict | None,
    router_table_by_router_id: dict,
    primary_bbr_observation: dict | None,
    network_topology_map: dict,
    extaddr_to_rloc: dict,
    checkpoint_filepath: str | None,
    final_output_path: str | os.PathLike | None = None,
    collection_context: dict | None = None,
    attempt_levels: Sequence[int] = MULTICAST_NETWORK_ATTEMPT_LEVELS,
    aggregate_checkpoint: _AggregateCheckpoint | None = None,
    overlay_stage: str = "multicast-network",
) -> dict:
    """Fetches, atomically persists, and merges multicast topology data.

    Persistence is enabled only when final_output_path is supplied.
    """
    
    network_topology_map_multicast = fetch_network_diag_topology_multicast_network(
        extaddr_map,
        thread_network_info,
        router_table_by_router_id,
        primary_bbr_observation,
        final_output_path=final_output_path,
        collection_context=collection_context,
        attempt_levels=attempt_levels,
        on_attempt=(
            (lambda records: aggregate_checkpoint.overlay(records, overlay_stage))
            if aggregate_checkpoint is not None else None
        ),
    )

    if network_topology_map_multicast:
        logging.info(
            f"Multicast topology map has {len(network_topology_map_multicast)} devices (keyed by rloc16)"
        )

        # Merge multicast topology data into main topology map, keyed by rloc16
        for _, device_record in network_topology_map_multicast.items():
            _upsert_device_record(network_topology_map,
                                  device_record, extaddr_to_rloc)
        _refresh_response_histories(network_topology_map, collection_context)
        logging.info(
            f"After merging multicast data, topology map has {len(network_topology_map)} devices (keyed by rloc16)"
        )

        # Checkpoint thread device data to file after multicast collection before starting direct queries.
        if aggregate_checkpoint is not None:
            aggregate_checkpoint.save("multicast")
        else:
            save_topology_to_json_file(
                network_topology_map, checkpoint_filepath, checkpoint=True,
                include_otbr_role_evidence=True, stage="multicast",
            )
    else:
        logging.warning("Multicast topology map is empty or None")

    return network_topology_map_multicast


def _log_networkdiag_views(views: list[CollectionOutcome], stage: str) -> None:
    for view in views:
        log_event(
            "target_outcome", source=view.source, command=view.command,
            stage=view.stage, **view.event_fields(),
        )
    for phase in ("initial", "effective"):
        log_outcome_summary(
            views, source="otbr-cli", command="networkdiag fetch-all",
            stage=stage, status_phase=phase,
        )


def fetch_network_diag_topology_detail_routers(
    router_rlocs: list,
    network_topology_map: dict,
    extaddr_map: dict,
    router_table_by_router_id: dict,
    ipv6_addresses: dict,
    omr_ipv6addr_prefix: str | None,
    meshlocal_prefix: str | None,
    extaddr_to_rloc: dict,
    checkpoint_filepath: str | None,
    collection_context: dict | None = None,
) -> None:
    """Fetches per-router diagnostics and merges results into the topology map."""
    if collection_context is None:
        collection_context = create_diagnostic_collection_context()
    log_event(
        "stage_start", source="otbr-cli", command="networkdiag fetch-all",
        stage="router", targets=len(router_rlocs),
    )
    views: list[CollectionOutcome] = []
    for current, rloc16 in enumerate(router_rlocs, 1):
        verified_attempts: list[CollectionAttempt] = []
        started_at = time.monotonic()
        parsed_record_start = (
            len(collection_context.get("parsed_records", []))
            if collection_context is not None else 0
        )
        try:
            # Attempt logic for networkdiagnostic get in case of transient errors or unresponsive nodes, 
            # Retry N times with some delay before giving up and adding with default values
            # Multiple attempts may give {DETAILED, MEDIUM, SIMPLE}
            attempts = 2
            delay_start = 0.1  # seconds

            # Initialize
            network_topology_node = None
            prior_network_topology_node = None

            # Only records with TLV response history can skip direct queries.
            record_exists = False
            if rloc16 in network_topology_map:
                network_topology_node = network_topology_map[rloc16]
                # Validate that the existing record is a dict, not a string or other type
                if not isinstance(network_topology_node, dict):
                    logging.error(
                        f"RLOC16 {rloc16} has invalid data type in topology map: {type(network_topology_node)}. Expected dict, got {network_topology_node}. Will re-fetch."
                    )
                    network_topology_node = None
                    record_exists = False
                elif (
                    "tlv_response_history" in network_topology_node
                    or "tlvResponseHistory" in network_topology_node
                ):
                    prior_network_topology_node = deepcopy(network_topology_node)
                    history = network_topology_node.get(
                        "tlv_response_history",
                        network_topology_node.get("tlvResponseHistory"),
                    )
                    if isinstance(history, list):
                        history = [
                            observation for observation in history
                            if isinstance(observation, dict)
                            and observation.get("capture_stage", observation.get("captureStage"))
                            != "multicast-nodes"
                        ]
                    response_values = summarize_tlv_response_values(history)
                    response_ids = (
                        response_values.split()
                        if isinstance(response_values, str) else None
                    )
                    record_exists = (
                        bool(history)
                        and response_ids is not None
                        and len(response_ids) > 3
                    )
                    if record_exists:
                        logging.info(
                            "RLOC16 %s direct query skipped: sufficient multicast response coverage (%d application TLV IDs).",
                            rloc16,
                            len(response_ids),
                        )
                    else:
                        logging.info(
                            "RLOC16 %s direct query attempted: insufficient or unavailable multicast response coverage.",
                            rloc16,
                        )
                else:
                    prior_network_topology_node = deepcopy(network_topology_node)
                    logging.info(
                        f"RLOC16 {rloc16} has no TLV response history, proceeding with direct query."
                    )
                if not record_exists:
                    network_topology_node = None
        except Exception as e:
            logging.error(
                f"Error processing RLOC16 {rloc16} in initial check: {e}")
            logging.error(
                f"rloc16: {rloc16}, network_topology_map keys: {list(network_topology_map.keys())[:10]}"
            )
            raise

        # If record does exist then SKIP direct call attempts but still check if we need to expand children for this node if expand_children is True, since the multicast query might not have included the child table data for this node if it was using a simpler TLV set. So we can still enrich the existing node data with child information if needed by doing a direct query just for the child table TLV, but we can skip the full diagnostic query with all TLVs since we already have that data from the multicast response.

        # If record does not exist in topology map the direct query with attempts
        if not record_exists:
            # Start with ROUTER TLV_VALUES_DETAILED for first attempt
            tlv_detail_level = 500  # DETAILED

            for attempt_idx in range(attempts):
                # Routers
                match attempt_idx:
                    case 0:
                        tlv_detail_level = 500  # DETAILED
                    case 1:
                        tlv_detail_level = 490  # MEDIUM
                    case 2:
                        tlv_detail_level = 480  # BASIC
                    case _:
                        tlv_detail_level = 480  # BASIC

                # Get TLV values for current detail level
                tlv_values = get_tlv_values_for_detail_level(tlv_detail_level)

                # On retry attempts
                if attempt_idx > 0:
                    logging.info(
                        f"Router Node {rloc16} not found after {attempt_idx} attempts, trying with tlv_detail_level {tlv_detail_level} {get_tlv_values_for_detail_level(tlv_detail_level)} TLV set."
                    )

                network_topology_node = fetch_network_diag_for_device(
                    rloc16,
                    meshlocal_prefix,
                    extaddr_map,
                    router_table_by_router_id,
                    ipv6_addresses,
                    tlv_detail_level,
                    **(
                        {
                            "collection_context": collection_context,
                            "capture_stage": "direct-router",
                            "capture_attempt_index": attempt_idx,
                        }
                        if collection_context is not None else {}
                    ),
                )
                verified_attempts.append(CollectionAttempt(
                    "initial" if attempt_idx == 0 else "request_fallback",
                    "completed" if network_topology_node is not None else "failed",
                    evidence_ref=f"direct-router:{rloc16}:{attempt_idx}",
                ))
                if network_topology_node is not None:
                    break
                logging.info(
                    f"Router Node {rloc16} not found, retrying in {delay_start} seconds..."
                )
                # if last iteration skip sleep to avoid unnecessary delay before giving up and adding with default values
                if attempt_idx < attempts - 1:
                    # Increase delay with each retry
                    l_delay = delay_start * (attempt_idx + 1)
                    logging.info(
                        f"Waiting for {l_delay} seconds before next retry...{attempt_idx + 1} of {attempts}"
                    )
                    time.sleep(l_delay)

        if collection_context is not None:
            canonical_rloc16 = get_canonical_rloc16({"rloc16": rloc16})
            for captured_record in collection_context.get("parsed_records", [])[parsed_record_start:]:
                captured_rloc16 = get_canonical_rloc16(captured_record)
                if not captured_rloc16 or captured_rloc16 == canonical_rloc16:
                    continue
                captured_record = deepcopy(captured_record)
                _attach_router_id(captured_record, router_table_by_router_id)
                _enrich_device_role_and_prefix_flags(
                    captured_record, meshlocal_prefix, omr_ipv6addr_prefix
                )
                _enrich_device_route_data_with_router_info(
                    captured_record, router_table_by_router_id
                )
                before = deepcopy(network_topology_map.get(captured_rloc16))
                _upsert_device_record(
                    network_topology_map, captured_record, extaddr_to_rloc
                )
                if network_topology_map.get(captured_rloc16) != before:
                    save_topology_to_json_file(
                        network_topology_map,
                        checkpoint_filepath,
                        checkpoint=True,
                        include_otbr_role_evidence=True,
                        stage="router",
                    )

        if network_topology_node is None:
            # Preserve existing multicast data when direct enrichment fails.
            fallback_created = rloc16 not in network_topology_map
            if prior_network_topology_node is not None:
                network_topology_map[rloc16] = prior_network_topology_node
            else:
                network_topology_map[rloc16] = _build_unknown_device_record(
                    rloc16, "router", ipv6_addresses, omr_ipv6addr_prefix, meshlocal_prefix
                )
            _merge_tlv_response_history(
                network_topology_map[rloc16],
                _history_for_query_target(
                    collection_context,
                    "direct-router",
                    rloc16,
                    util_network.build_rloc16_ipv6_address(
                        meshlocal_prefix,
                        util_network.strip_rloc16_hex_prefix(rloc16),
                    ) if meshlocal_prefix else None,
                ),
            )
            history_changed = _refresh_response_histories(
                network_topology_map, collection_context
            )
            if prior_network_topology_node is not None:
                history_changed = True
            if fallback_created or history_changed:
                save_topology_to_json_file(
                    network_topology_map,
                    checkpoint_filepath,
                    checkpoint=True,
                    include_otbr_role_evidence=True,
                    stage="router",
                )
        else:
            _merge_tlv_response_history(
                network_topology_node,
                _history_for_query_target(
                    collection_context,
                    "direct-router",
                    rloc16,
                    util_network.build_rloc16_ipv6_address(
                        meshlocal_prefix,
                        util_network.strip_rloc16_hex_prefix(rloc16),
                    ) if meshlocal_prefix else None,
                ),
            )
            # router node found
            # Enrich device record with role classification and prefix-based flags
            try:
                _enrich_device_role_and_prefix_flags(
                    network_topology_node, meshlocal_prefix, omr_ipv6addr_prefix
                )
            except Exception as e:
                logging.error(f"Error enriching device role for {rloc16}: {e}")
                logging.error(
                    f"network_topology_node type: {type(network_topology_node)}, value: {network_topology_node}"
                )
                raise

            # Merge with existing data in topology map if present (e.g. from multicast query) to enrich the node data with any missing fields that we couldn't get from the direct query due to unresponsive node or TLV issues, this way we can have the most complete data possible for each node by combining the results from both the multicast and direct queries, and we can also handle cases where some nodes might only respond to one of the query types but not the other.
            is_new_record = rloc16 not in network_topology_map
            _upsert_device_record(
                network_topology_map, network_topology_node, extaddr_to_rloc
            )
            history_changed = _refresh_response_histories(
                network_topology_map, collection_context
            )

            if is_new_record:
                logging.info(
                    f"Added router node {rloc16} {network_topology_node.get('extaddr', 'Unknown')} {network_topology_node.get('device_label', 'Unknown')} to topology map. {attempt_idx+1}/{attempts} attempts.  TLV detail level: {tlv_detail_level} {get_tlv_values_for_detail_level(tlv_detail_level)}"
                )
                logging.info(
                    f"Found {len(network_topology_map)} unique devices so far"
                )
            if is_new_record or history_changed:
                save_topology_to_json_file(
                    network_topology_map,
                    checkpoint_filepath,
                    checkpoint=True,
                    include_otbr_role_evidence=True,
                    stage="router",
                )
        status: Status = "skipped" if record_exists else (
            "completed" if network_topology_node is not None else "failed"
        )
        views.append(CollectionOutcome(
            source="otbr-cli", command="networkdiag fetch-all", stage="router",
            target=str(rloc16),
            initial_status=verified_attempts[0].status if verified_attempts else status,
            effective_status=status, attempts=tuple(verified_attempts),
            response="observed" if status == "completed" else "unknown",
            response_evidence="direct" if status == "completed" else "unknown",
            recovery_state=(
                "recovered" if len(verified_attempts) > 1 and status == "completed" else
                "attempted" if len(verified_attempts) > 1 else "none"
            ),
            recovery_kind="request_fallback" if len(verified_attempts) > 1 else "none",
            original_reason_code=(
                "already_collected" if record_exists
                else "diagnostic-result-missing"
                if any(attempt.status == "failed" for attempt in verified_attempts)
                else None
            ),
        ))
        log_event(
            "target_progress", source="otbr-cli", command="networkdiag fetch-all",
            stage="router", progress=f"[{current}/{len(router_rlocs)}]",
            current=current, total=len(router_rlocs), target=rloc16,
            status="skipped" if record_exists else (
                "completed" if network_topology_node is not None else "failed"
            ), elapsed_s=time.monotonic() - started_at,
        )
    log_event(
        "collector_summary", source="otbr-cli", command="networkdiag fetch-all",
        stage="router", targets=len(router_rlocs), processed=len(router_rlocs),
        records=len(network_topology_map),
    )
    _log_networkdiag_views(views, "router")
    summary = summarize_outcomes(views)
    if summary.terminal_statuses["failed"]:
        logging.warning(
            "Router diagnostic collection incomplete: %d/%d routers completed direct queries; "
            "%d returned no matching parsed result; "
            "%d skipped direct queries using existing multicast results. "
            "Topology currently contains %d records; "
            "record count does not establish diagnostic coverage.",
            summary.terminal_statuses["completed"], summary.population,
            summary.terminal_statuses["failed"], summary.terminal_statuses["skipped"],
            len(network_topology_map),
        )


@dataclass(frozen=True)
class ChildFetchAttempt:
    index: int
    detail_level: int
    tlv_values: str
    delay_after_failure_s: float | None

    def __post_init__(self) -> None:
        if self.index < 0:
            raise ValueError("Child fetch attempt index cannot be negative")
        if self.detail_level not in (150, 155, 160, 170, 175, 180, 190, 200):
            raise ValueError("Child fetch attempt has an invalid detail level")
        if self.tlv_values != get_tlv_values_for_detail_level(self.detail_level):
            raise ValueError("Child fetch attempt TLVs do not match its detail level")
        if self.delay_after_failure_s is not None and self.delay_after_failure_s < 0:
            raise ValueError("Child fetch attempt delay cannot be negative")


@dataclass(frozen=True)
class ChildFetchPolicy:
    mode: Literal["fast", "detail"]
    minimum_attempts: int
    attempts: tuple[ChildFetchAttempt, ...]
    stop_after_first_response: bool
    satisfied_detail_level: int = 200

    def __post_init__(self) -> None:
        if not self.attempts or not 1 <= self.minimum_attempts <= len(self.attempts):
            raise ValueError("Child fetch policy has an invalid attempt range")
        if tuple(attempt.index for attempt in self.attempts) != tuple(range(len(self.attempts))):
            raise ValueError("Child fetch attempt indexes must be contiguous")
        if self.attempts[-1].delay_after_failure_s is not None:
            raise ValueError("Final child fetch attempt cannot have a delay")


@dataclass(frozen=True)
class ChildFetchTarget:
    parent_rloc16: str
    child_rloc16: str
    child_record: dict[str, Any]


@dataclass(frozen=True)
class ChildFetchOutcome:
    target: ChildFetchTarget
    policy_mode: str
    observations: tuple[dict[str, Any], ...]
    attempted: tuple[ChildFetchAttempt, ...]
    terminal_reason: Literal[
        "responded", "exhausted", "already-satisfied", "retained-prior"
    ]


@dataclass(frozen=True)
class ChildMutation:
    changed: bool
    kind: Literal["added", "updated", "moved", "fallback", "unchanged"]
    rloc16: str


@dataclass(frozen=True)
class ChildPingOutcome:
    target: ChildFetchTarget
    status: Literal["reply", "no-reply", "unavailable", "error", "not-attempted"]
    target_address: str | None = None
    result: otbr_cli_device.PingResult | None = None


def child_fetch_outcome_view(
    outcome: ChildFetchOutcome, ping: ChildPingOutcome | None = None,
    *, previous_outcomes: Sequence[ChildFetchOutcome] = (),
) -> CollectionOutcome:
    responded = {
        row["last_attempt_responded"] for row in outcome.observations
        if type(row.get("last_attempt_responded")) is int
    }
    history_known = len(responded) == len(outcome.observations) and responded.issubset(
        {attempt.index for attempt in outcome.attempted}
    )
    attempts: list[CollectionAttempt] = []
    previous: ChildFetchAttempt | None = None
    for attempt in outcome.attempted if history_known else ():
        kind = (
            "initial" if previous is None else
            "same_set_retry" if attempts[-1].status == "failed"
            and attempt.tlv_values == previous.tlv_values else
            "request_fallback" if attempts[-1].status == "failed" else "unknown"
        )
        attempts.append(CollectionAttempt(
            kind, "completed" if attempt.index in responded else "failed",
            evidence_ref=f"direct-child-{outcome.policy_mode}:{outcome.target.child_rloc16}:{attempt.index}",
        ))
        previous = attempt
    statuses: dict[str, Status] = {
        "responded": "completed", "exhausted": "failed",
        "already-satisfied": "skipped", "retained-prior": "partial",
    }
    status = statuses[outcome.terminal_reason]
    recovery = attempts[-1] if attempts and attempts[-1].kind in {
        "same_set_retry", "request_fallback",
    } else None
    response = "observed" if outcome.observations else "unknown"
    evidence = "direct" if outcome.observations else "unknown"
    if not outcome.observations and ping is not None and ping.target == outcome.target:
        if ping.status in {"reply", "no-reply"}:
            response = "observed" if ping.status == "reply" else "not_observed"
            evidence = "ping"
    view = CollectionOutcome(
        source="otbr-cli", command="networkdiag fetch-all", stage="child",
        target=outcome.target.child_rloc16,
        initial_status=attempts[0].status if attempts else status,
        effective_status=status, original_effective_status=outcome.terminal_reason,
        response=response, response_evidence=evidence, attempts=tuple(attempts),
        recovery_state=(
            "recovered" if recovery and recovery.status == "completed" else
            "attempted" if recovery else "unknown"
        ),
        recovery_kind=recovery.kind if recovery else "unknown",
        original_reason_code="already_collected" if status == "skipped" else None,
    )
    if not previous_outcomes:
        return view
    if any(previous.target != outcome.target for previous in previous_outcomes):
        raise ValueError("Child outcome history contains different targets")
    previous_views = [child_fetch_outcome_view(previous) for previous in previous_outcomes]
    history = tuple(attempt for prior in previous_views for attempt in prior.attempts)
    detail_attempts = tuple(
        replace(attempt, kind="child_detail")
        if index == 0 and outcome.policy_mode == "detail" else attempt
        for index, attempt in enumerate(view.attempts)
    )
    observed_before = any(prior.response == "observed" for prior in previous_views)
    detail_recovery = outcome.policy_mode == "detail" and bool(view.attempts) and any(
        prior.effective_status == "failed" and prior.attempts for prior in previous_views
    )
    return replace(
        view, initial_status=previous_views[0].initial_status,
        original_status=previous_views[0].original_status,
        attempts=history + detail_attempts,
        response="observed" if observed_before else view.response,
        response_evidence="direct" if observed_before else view.response_evidence,
        recovery_state=(
            ("recovered" if view.effective_status == "completed" else "attempted")
            if detail_recovery else view.recovery_state
        ),
        recovery_kind="child_detail" if detail_recovery else view.recovery_kind,
    )


def build_child_fetch_policies(
    fast_enabled: bool,
    detail_enabled: bool,
    delay_start: float = 0.25,
    delay_max: float = 2.0,
) -> tuple[ChildFetchPolicy, ...]:
    policies = []
    schedules = (
        ("fast", 4, (175, 170, 155, 150), True),
        ("detail", 8, (150, 155, 160, 170, 170, 180, 190, 200), False),
    )
    for mode, minimum_attempts, levels, stop_after_first in schedules:
        if (mode == "fast" and not fast_enabled) or (mode == "detail" and not detail_enabled):
            continue
        attempts = tuple(
            ChildFetchAttempt(
                index=index,
                detail_level=level,
                tlv_values=get_tlv_values_for_detail_level(level),
                delay_after_failure_s=(
                    min(delay_start * (index + 1), delay_max)
                    if index < len(levels) - 1 else None
                ),
            )
            for index, level in enumerate(levels)
        )
        policies.append(ChildFetchPolicy(mode, minimum_attempts, attempts, stop_after_first))
    return tuple(policies)


def collect_child_fetch_targets(
    router_rlocs: Sequence[str], topology_map: dict
) -> tuple[ChildFetchTarget, ...]:
    targets = []
    seen = set()
    for parent_rloc16 in router_rlocs:
        parent = topology_map.get(parent_rloc16)
        if not isinstance(parent, dict):
            logging.warning("Router node %s not found in topology map when attempting to expand children. Skipping child expansion for this node.", parent_rloc16)
            continue
        children = parent.get("children", [])
        if not isinstance(children, list):
            logging.warning("Children for %s is not a list: %s. Converting to list.", parent_rloc16, type(children))
            children = [children] if children else []
        for child in children:
            if not isinstance(child, dict):
                logging.warning("Child for %s is not a dict: %s, value: %s. Skipping.", parent_rloc16, type(child), child)
                continue
            child_rloc16 = get_canonical_rloc16(child)
            if not child_rloc16 or child_rloc16 in seen:
                continue
            seen.add(child_rloc16)
            targets.append(ChildFetchTarget(parent_rloc16, child_rloc16, deepcopy(child)))
    return tuple(targets)


def fetch_child_with_retries(
    target: ChildFetchTarget,
    policy: ChildFetchPolicy,
    prior_state: dict,
    fetch: Callable[[ChildFetchTarget, ChildFetchAttempt], dict | None],
    delay: Callable[[float], None],
) -> ChildFetchOutcome:
    if prior_state.get("last_attempt_tlv_detail_level", -1) >= policy.satisfied_detail_level:
        return ChildFetchOutcome(target, policy.mode, (), (), "already-satisfied")
    if policy.mode == "fast" and _has_fast_child_diagnostic_coverage(
        prior_state, target.child_rloc16
    ):
        return ChildFetchOutcome(target, policy.mode, (), (), "already-satisfied")

    observations = []
    attempted = []
    for attempt in policy.attempts:
        attempted.append(attempt)
        observation = fetch(target, attempt)
        if observation is not None:
            copied = deepcopy(observation)
            copied["last_attempt_responded"] = attempt.index
            copied["last_attempt_tlv_detail_level"] = attempt.detail_level
            observations.append(copied)
            if policy.stop_after_first_response:
                return ChildFetchOutcome(target, policy.mode, tuple(observations), tuple(attempted), "responded")
            continue

        if observations or (
            prior_state.get("last_attempt_responded", -1) >= 0
            and prior_state.get("last_attempt_tlv_detail_level", -1) >= 0
        ):
            return ChildFetchOutcome(target, policy.mode, tuple(observations), tuple(attempted), "retained-prior")
        if attempt.index == policy.minimum_attempts - 1 or attempt.index == len(policy.attempts) - 1:
            return ChildFetchOutcome(target, policy.mode, tuple(observations), tuple(attempted), "exhausted")
        if attempt.delay_after_failure_s is not None:
            delay(attempt.delay_after_failure_s)

    return ChildFetchOutcome(target, policy.mode, tuple(observations), tuple(attempted), "responded")


def _has_fast_child_diagnostic_coverage(
    record: object, child_rloc16: str
) -> bool:
    if not isinstance(record, dict):
        return False

    extaddr = get_canonical_ext_address(record)
    if (
        not re.fullmatch(r"[0-9a-f]{16}", extaddr)
        or is_placeholder_ext_address(extaddr)
    ):
        return False

    expected_rloc16 = get_canonical_rloc16({"rloc16": child_rloc16})
    if not expected_rloc16 or get_canonical_rloc16(record) != expected_rloc16:
        return False

    mode = record.get("mode")
    required_mode_fields = ("rx_on_when_idle", "device_type", "network_data")
    if not isinstance(mode, dict) or any(
        type(mode.get(field)) is not int or mode[field] not in (0, 1)
        for field in required_mode_fields
    ):
        return False

    ipv6_addrs = record.get("ipv6_addrs")
    if not isinstance(ipv6_addrs, list) or not ipv6_addrs:
        return False
    try:
        for address in ipv6_addrs:
            if not isinstance(address, str) or not address.strip():
                return False
            ipaddress.IPv6Address(address)
    except ValueError:
        return False

    return True


def ping_child_after_diagnostic_exhaustion(
    target: ChildFetchTarget,
    topology_map: dict,
    ping: Callable[[otbr_cli_device.PingRequest], otbr_cli_device.PingResult] | None = None,
) -> ChildPingOutcome:
    parent = topology_map.get(target.parent_rloc16)
    parent_addresses = parent.get("ipv6_addrs", []) if isinstance(parent, dict) else []
    target_address = util_network.derive_child_rloc_ipv6_address(
        parent_addresses,
        target.parent_rloc16,
        target.child_rloc16,
    )
    if target_address is None:
        return ChildPingOutcome(target, "unavailable")

    try:
        result = (ping or otbr_cli_device.ping_device)(
            otbr_cli_device.PingRequest(
                target=target_address,
                count=1,
                timeout_seconds=otbr_cli_device.PING_SED_DEFAULT_TIMEOUT,
            )
        )
    except Exception as exc:
        logging.warning(
            "Child ping failed for child %s via parent %s at %s: %s",
            target.child_rloc16,
            target.parent_rloc16,
            target_address,
            exc,
        )
        return ChildPingOutcome(target, "error", target_address)

    if result.error_category == "none" and result.received > 0:
        status = "reply"
    elif result.error_category == "timeout":
        status = "no-reply"
    else:
        status = "error"
    logging.info(
        "Child ping child=%s parent=%s target=%s status=%s",
        target.child_rloc16,
        target.parent_rloc16,
        target_address,
        status,
    )
    return ChildPingOutcome(target, status, target_address, result)


def _child_ping_evidence(outcome: ChildPingOutcome | None) -> dict[str, Any]:
    if outcome is None:
        return {"status": "not-attempted"}
    evidence: dict[str, Any] = {"status": outcome.status}
    if outcome.target_address is not None:
        evidence["target"] = outcome.target_address
    if outcome.result is not None:
        evidence.update({
            "sent": outcome.result.sent,
            "received": outcome.result.received,
            "round_trip_samples_ms": list(outcome.result.round_trip_samples_ms),
            "round_trip_summary_ms": outcome.result.round_trip_summary_ms,
            "timeout_seconds": outcome.result.timeout_seconds,
            "observed_at": outcome.result.observed_at,
            "error_category": outcome.result.error_category,
        })
    elif outcome.status == "unavailable":
        evidence["error_category"] = "target-unavailable"
    elif outcome.status == "error":
        evidence["error_category"] = "local-dispatch"
    return evidence


def reconcile_child_fetch_outcome(
    outcome: ChildFetchOutcome,
    topology_map: dict,
    extaddr_to_rloc: dict,
    ipv6_addresses: dict,
    omr_ipv6addr_prefix: str | None,
    meshlocal_prefix: str | None,
    ping_outcome: ChildPingOutcome | None = None,
) -> ChildMutation:
    before = deepcopy(topology_map)
    prior_extaddr_rlocs = dict(extaddr_to_rloc)
    mutation_kind: Literal["added", "updated", "moved", "fallback", "unchanged"] = "unchanged"

    for observation in outcome.observations:
        child_node = deepcopy(observation)
        child_node["type"] = "child"
        _enrich_device_role_and_prefix_flags(child_node, meshlocal_prefix, omr_ipv6addr_prefix)
        extaddr = child_node.get("extaddr")
        if extaddr and prior_extaddr_rlocs.get(extaddr) not in (None, child_node.get("rloc16")):
            mutation_kind = "moved"
        elif child_node.get("rloc16") not in topology_map and mutation_kind != "moved":
            mutation_kind = "added"
        elif mutation_kind not in ("moved", "added"):
            mutation_kind = "updated"
        _upsert_device_record(topology_map, child_node, extaddr_to_rloc)

    if outcome.observations:
        record = topology_map.get(outcome.target.child_rloc16)
        if isinstance(record, dict):
            record["network_diagnostic_status"] = "responded"
            record["reachability"] = "reachable"
            record["ping"] = {"status": "not-attempted"}

    if not outcome.observations and outcome.terminal_reason == "exhausted":
        existing = topology_map.get(outcome.target.child_rloc16)
        known = (
            isinstance(existing, dict)
            and existing.get("extaddr")
            and not is_placeholder_ext_address(existing["extaddr"])
        )
        if not known:
            fallback = _build_unknown_device_record(
                outcome.target.child_rloc16, "child", ipv6_addresses,
                omr_ipv6addr_prefix, meshlocal_prefix,
            )
            _upsert_device_record(topology_map, fallback, extaddr_to_rloc)
            mutation_kind = "fallback"

        record = topology_map.get(outcome.target.child_rloc16)
        if isinstance(record, dict):
            record["network_diagnostic_status"] = "no-response"
            record["reachability"] = (
                "reachable"
                if ping_outcome is not None and ping_outcome.status == "reply"
                else "unknown"
            )
            record["ping"] = _child_ping_evidence(ping_outcome)

    changed = before != topology_map
    if changed and mutation_kind == "unchanged":
        mutation_kind = "updated"
    return ChildMutation(changed, mutation_kind if changed else "unchanged", outcome.target.child_rloc16)


def notify_child_checkpoint(
    mutation: ChildMutation,
    topology_map: dict,
    checkpoint_filepath: str | None,
    save: Callable[[dict, str | None], None] | None = None,
) -> None:
    if mutation.changed:
        (save or save_topology_to_json_file)(topology_map, checkpoint_filepath)


def fetch_network_diag_topology_expand_children(
    expand_children: bool,
    router_rlocs: list,
    network_topology_map: dict,
    extaddr_map: dict,
    router_table_by_router_id: dict,
    ipv6_addresses: dict,
    omr_ipv6addr_prefix: str | None,
    meshlocal_prefix: str | None,
    extaddr_to_rloc: dict,
    checkpoint_filepath: str | None,
    child_fetch_fast_mode_default: bool = True,
    child_fetch_detail_mode_default: bool = False,
    children_ping_fallback: bool = False,
    collection_context: dict | None = None,
) -> int:
    """Expands child-node diagnostics and merges child records into the topology map."""
    if not expand_children:
        log_event(
            "stage_skip", source="otbr-cli", command="networkdiag fetch-all",
            stage="child", reason="disabled",
        )
        return 0
    if collection_context is None:
        collection_context = create_diagnostic_collection_context()

    policies = build_child_fetch_policies(
        child_fetch_fast_mode_default, child_fetch_detail_mode_default
    )
    targets = collect_child_fetch_targets(router_rlocs, network_topology_map)
    log_event(
        "stage_start", source="otbr-cli", command="networkdiag fetch-all",
        stage="child", parents=len(router_rlocs), targets=len(targets),
    )
    views: list[CollectionOutcome] = []
    policy_views: dict[str, list[CollectionOutcome]] = {
        policy.mode: [] for policy in policies
    }
    multicast_fast_skips = 0
    for current, target in enumerate(targets, 1):
        started_at = time.monotonic()
        final_outcome = None
        policy_outcomes: list[ChildFetchOutcome] = []
        for policy in policies:
            prior_state = network_topology_map.get(target.child_rloc16, {})
            if not isinstance(prior_state, dict):
                logging.warning("Child node %s in topology map is not a dict. Skipping.", target.child_rloc16)
                break

            parsed_record_start = (
                len(collection_context.get("parsed_records", []))
                if collection_context is not None else 0
            )

            def fetch_child(current_target, attempt):
                fetch_arguments = (
                    current_target.child_rloc16,
                    meshlocal_prefix,
                    extaddr_map,
                    router_table_by_router_id,
                    ipv6_addresses,
                    attempt.detail_level,
                )
                if collection_context is None:
                    return fetch_network_diag_for_device(*fetch_arguments)
                return fetch_network_diag_for_device(
                    *fetch_arguments,
                    collection_context=collection_context,
                    capture_stage=f"direct-child-{policy.mode}",
                    capture_attempt_index=attempt.index,
                )

            outcome = fetch_child_with_retries(
                target,
                policy,
                prior_state,
                fetch_child,
                time.sleep,
            )
            final_outcome = outcome
            policy_outcomes.append(outcome)
            if policy.mode == "fast" and outcome.terminal_reason == "already-satisfied":
                history = prior_state.get("tlv_response_history") or []
                multicast_fast_skips += any(
                    isinstance(observation, dict)
                    and observation.get("capture_stage") in {"multicast-network", "multicast-nodes"}
                    for observation in history
                )
            policy_views[policy.mode].append(replace(
                child_fetch_outcome_view(outcome), stage=f"child.{policy.mode}",
            ))
            if collection_context is not None:
                for captured_record in collection_context.get("parsed_records", [])[parsed_record_start:]:
                    captured_rloc16 = get_canonical_rloc16(captured_record)
                    if not captured_rloc16 or captured_rloc16 == target.child_rloc16:
                        continue
                    captured_record = deepcopy(captured_record)
                    _enrich_device_role_and_prefix_flags(
                        captured_record, meshlocal_prefix, omr_ipv6addr_prefix
                    )
                    before = deepcopy(network_topology_map.get(captured_rloc16))
                    _upsert_device_record(
                        network_topology_map, captured_record, extaddr_to_rloc
                    )
                    if network_topology_map.get(captured_rloc16) != before:
                        save_topology_to_json_file(
                            network_topology_map,
                            checkpoint_filepath,
                            checkpoint=True,
                            include_otbr_role_evidence=True,
                            stage="child",
                        )
            if outcome.terminal_reason == "exhausted":
                if _refresh_response_histories(network_topology_map, collection_context):
                    save_topology_to_json_file(
                        network_topology_map,
                        checkpoint_filepath,
                        checkpoint=True,
                        include_otbr_role_evidence=True,
                        stage="child",
                    )
                continue
            mutation = reconcile_child_fetch_outcome(
                outcome,
                network_topology_map,
                extaddr_to_rloc,
                ipv6_addresses,
                omr_ipv6addr_prefix,
                meshlocal_prefix,
            )
            if collection_context is not None:
                child_record = network_topology_map.get(target.child_rloc16)
                if isinstance(child_record, dict):
                    old_history = deepcopy(child_record.get("tlv_response_history", []))
                    _merge_tlv_response_history(
                        child_record,
                        _history_for_query_target(
                            collection_context,
                            ("direct-child-fast", "direct-child-detail"),
                            target.child_rloc16,
                            util_network.build_rloc16_ipv6_address(
                                meshlocal_prefix,
                                util_network.strip_rloc16_hex_prefix(target.child_rloc16),
                            ) if meshlocal_prefix else None,
                        ),
                    )
                    if child_record.get("tlv_response_history", []) != old_history:
                        mutation = ChildMutation(True, "updated", target.child_rloc16)
                if _refresh_response_histories(network_topology_map, collection_context):
                    mutation = ChildMutation(True, "updated", target.child_rloc16)
            notify_child_checkpoint(
                mutation, network_topology_map, checkpoint_filepath,
                save_topology_to_json_file,
            )

        if final_outcome is None or final_outcome.terminal_reason != "exhausted":
            views.append(
                child_fetch_outcome_view(
                    final_outcome, previous_outcomes=policy_outcomes[:-1],
                ) if final_outcome is not None else
                CollectionOutcome(
                    source="otbr-cli", command="networkdiag fetch-all", stage="child",
                    target=target.child_rloc16, initial_status="skipped",
                    effective_status="skipped",
                )
            )
            log_event(
                "target_progress", source="otbr-cli", command="networkdiag fetch-all",
                stage="child", progress=f"[{current}/{len(targets)}]",
                current=current, total=len(targets), target=target.child_rloc16,
                status=final_outcome.terminal_reason if final_outcome else "skipped",
                elapsed_s=time.monotonic() - started_at,
            )
            continue
        ping_outcome = (
            ping_child_after_diagnostic_exhaustion(target, network_topology_map)
            if children_ping_fallback
            else None
        )
        views.append(child_fetch_outcome_view(
            final_outcome, ping_outcome, previous_outcomes=policy_outcomes[:-1],
        ))
        mutation = reconcile_child_fetch_outcome(
            final_outcome,
            network_topology_map,
            extaddr_to_rloc,
            ipv6_addresses,
            omr_ipv6addr_prefix,
            meshlocal_prefix,
            ping_outcome,
        )
        if collection_context is not None:
            child_record = network_topology_map.get(target.child_rloc16)
            if isinstance(child_record, dict):
                old_history = deepcopy(child_record.get("tlv_response_history", []))
                _merge_tlv_response_history(
                    child_record,
                    _history_for_query_target(
                        collection_context,
                        ("direct-child-fast", "direct-child-detail"),
                        target.child_rloc16,
                        util_network.build_rloc16_ipv6_address(
                            meshlocal_prefix,
                            util_network.strip_rloc16_hex_prefix(target.child_rloc16),
                        ) if meshlocal_prefix else None,
                    ),
                )
                if child_record.get("tlv_response_history", []) != old_history:
                    mutation = ChildMutation(True, "updated", target.child_rloc16)
            if _refresh_response_histories(network_topology_map, collection_context):
                mutation = ChildMutation(True, "updated", target.child_rloc16)
        notify_child_checkpoint(
            mutation, network_topology_map, checkpoint_filepath,
            save_topology_to_json_file,
        )
        log_event(
            "target_progress", source="otbr-cli", command="networkdiag fetch-all",
            stage="child", progress=f"[{current}/{len(targets)}]",
            current=current, total=len(targets), target=target.child_rloc16,
            status=final_outcome.terminal_reason,
            elapsed_s=time.monotonic() - started_at,
        )
    log_event(
        "collector_summary", source="otbr-cli", command="networkdiag fetch-all",
        stage="child", targets=len(targets), processed=len(targets),
        records=len(network_topology_map),
    )
    _log_networkdiag_views(views, "child")
    for mode, population in policy_views.items():
        _log_networkdiag_views(population, f"child.{mode}")
    return multicast_fast_skips


def fetch_network_diag_topology(
    extaddr_map=None,
    thread_network_info=None,
    expand_children=True,
    td_data_dir=None,
    child_fetch_fast_mode_default: bool = True,
    child_fetch_detail_mode_default: bool = False,
    children_ping_fallback: bool = False,
    checkpoint_filepath=None,
    final_output_path=None,
    collection_context: dict | None = None,
    *,
    multicast_nodes: bool = False,
):
    """Maps the full network topology and returns a Python dictionary.

    When td_data_dir is supplied, collection stages atomically refresh their
    established standalone snapshots before their results return to this
    aggregate collector. Aggregate checkpoints and final output remain separate.
    """

    # expand_children controls whether to perform additional queries for each router to get their child table data and include that in the topology map.
    # Set to True to also query and include child nodes in the topology map (will increase runtime significantly)
    # Set to False to only get parent nodes without expanding children

    # 1. Initialize topology map and extaddr tracking
    network_topology_map = {}
    if collection_context is None:
        collection_context = create_diagnostic_collection_context()

    # Create checkpoint filename for saving intermediate results during topology mapping.
    if checkpoint_filepath is None and td_data_dir is not None:
        checkpoint_filename = create_checkpoint_filename(
            OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
        )
        checkpoint_filepath = data_file_path(checkpoint_filename, td_data_dir)
    logging.debug("Checkpoint filepath: %s", checkpoint_filepath)

    router_table_output_path = None
    meshdiag_output_path = None
    multicast_output_path = None
    if td_data_dir is not None:
        router_table_output_path = data_file_path(
            OTBR_CLI_ROUTER_TABLE_FILENAME,
            td_data_dir,
        )
        meshdiag_output_path = data_file_path(
            OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME,
            td_data_dir,
        )
        multicast_output_path = data_file_path(
            OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
            td_data_dir,
        )

    # Track extaddr -> rloc16 mapping to detect duplicate devices with changed RLOC16
    extaddr_to_rloc = {}

    # 2. Get OMR prefix
    omr_ipv6addr_prefix = util_network.resolve_omr_network(thread_network_info)

    # 3. Get meshlocal prefix / rloc prefix from thread_network_info for building RLOC IPv6 addresses
    meshlocal_prefix = (
        thread_network_info["prefix_meshlocal_ipv6addr_prefix"]
        if thread_network_info and "prefix_meshlocal_ipv6addr_prefix" in thread_network_info
        else None
    )

    # 4. Get all active routers (potential parents)
    (
        router_table_data,
        router_rlocs,
        router_table_by_router_id,
    ) = fetch_network_diag_topology_router_table(
        extaddr_map,
        network_topology_map,
        extaddr_to_rloc,
        checkpoint_filepath,
        final_output_path=router_table_output_path,
    )

    primary_bbr_observation = _collect_primary_bbr_observation()

    # 5. Query meshdiag topology and merge router records
    meshdiag_topology_data = fetch_network_diag_topology_meshdiag_topology(
        extaddr_map,
        thread_network_info,
        network_topology_map,
        extaddr_to_rloc,
        checkpoint_filepath,
        final_output_path=meshdiag_output_path,
    )

    # 6. Build IPv6 map for lookup by RLOC16
    ipv6_addresses = fetch_network_diag_topology_ipv6_addresses(
        meshdiag_topology_data)

    # Resolve ff33 first so its opt-in hybrid can safely trim the ff03 ladder.
    nodes_summary = {}
    multicast_nodes_group = None
    multicast_network_attempt_levels = MULTICAST_NETWORK_ATTEMPT_LEVELS
    ff03_fallback_ran = False
    if multicast_nodes:
        nodes_summary = {
            "multicast_nodes_ran": False, "multicast_nodes_group": None,
            "multicast_nodes_responders": 0,
            "ff03_fallback_ran": False,
            "ff03_fallback_responders": 0,
        }
        info = thread_network_info if thread_network_info is not None else {}
        try:
            multicast_nodes_group = _resolve_multicast_nodes_group(info)
        except util_network.PrefixFetchError as exc:
            logging.warning("Skipping All Thread Nodes multicast: %s", exc)
            log_event("stage_skip", source="otbr-cli", command="networkdiag fetch-all",
                      stage="multicast-nodes", reason_code=exc.reason_code)
        else:
            multicast_network_attempt_levels = MULTICAST_NETWORK_HYBRID_ATTEMPT_LEVELS

    # 7. Query multicast networkdiag and merge discovered records
    aggregate_checkpoint = _AggregateCheckpoint(
        network_topology_map, extaddr_to_rloc, checkpoint_filepath, collection_context,
    )
    multicast_network_records = fetch_network_diag_topology_multicast(
        extaddr_map,
        thread_network_info,
        router_table_by_router_id,
        primary_bbr_observation,
        network_topology_map,
        extaddr_to_rloc,
        checkpoint_filepath,
        final_output_path=multicast_output_path,
        collection_context=collection_context,
        attempt_levels=multicast_network_attempt_levels,
        aggregate_checkpoint=aggregate_checkpoint,
    )

    if multicast_nodes_group is not None:
        filename = OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME
        responders = _collect_multicast_nodes(
            multicast_nodes_group, thread_network_info or {}, extaddr_map,
            router_table_by_router_id, primary_bbr_observation,
            data_file_path(create_checkpoint_filename(filename), td_data_dir) if td_data_dir is not None else None,
            data_file_path(filename, td_data_dir) if td_data_dir is not None else None,
            collection_context,
            on_attempt=lambda records: aggregate_checkpoint.overlay(records, "multicast-nodes"),
        )
        for record in responders.values():
            _upsert_device_record(network_topology_map, record, extaddr_to_rloc)
        aggregate_checkpoint.save("multicast-nodes")
        nodes_summary.update(
            multicast_nodes_ran=True,
            multicast_nodes_group=multicast_nodes_group,
            multicast_nodes_responders=len(responders),
        )
        if not responders:
            ff03_fallback_ran = True
            nodes_summary["ff03_fallback_ran"] = True
            logging.warning(
                "All Thread Nodes multicast returned no parsed responders; "
                "retrying ff03 levels 480 and 460"
            )
            fallback_records = fetch_network_diag_topology_multicast(
                extaddr_map,
                thread_network_info,
                router_table_by_router_id,
                primary_bbr_observation,
                network_topology_map,
                extaddr_to_rloc,
                checkpoint_filepath,
                final_output_path=None,
                collection_context=collection_context,
                attempt_levels=MULTICAST_NETWORK_HYBRID_FALLBACK_ATTEMPT_LEVELS,
                aggregate_checkpoint=aggregate_checkpoint,
                overlay_stage="multicast-fallback",
            )
            ff03_extaddr_to_rloc = {}
            for rloc16, record in multicast_network_records.items():
                extaddr = get_canonical_ext_address(record)
                if extaddr:
                    ff03_extaddr_to_rloc[extaddr] = rloc16
            for record in fallback_records.values():
                _upsert_device_record(
                    multicast_network_records, record, ff03_extaddr_to_rloc
                )
            _refresh_response_histories(
                multicast_network_records, collection_context
            )
            nodes_summary["ff03_fallback_responders"] = len(fallback_records)
            if multicast_output_path is not None:
                save_topology_to_json_file(
                    multicast_network_records,
                    multicast_output_path,
                    include_otbr_role_evidence=True,
                )

    if ff03_fallback_ran:
        multicast_network_attempt_levels = (
            *multicast_network_attempt_levels,
            *MULTICAST_NETWORK_HYBRID_FALLBACK_ATTEMPT_LEVELS,
        )
    log_event(
        "collector_summary", source="otbr-cli", command="networkdiag fetch-all",
        stage="multicast-network",
        ff03_tlv_ladder=[
            get_tlv_values_for_detail_level(level)
            for level in multicast_network_attempt_levels
        ],
    )

    # 7b. Query per-router details and merge
    fetch_network_diag_topology_detail_routers(
        router_rlocs,
        network_topology_map,
        extaddr_map,
        router_table_by_router_id,
        ipv6_addresses,
        omr_ipv6addr_prefix,
        meshlocal_prefix,
        extaddr_to_rloc,
        checkpoint_filepath,
        collection_context,
    )

    # 8. Expand child nodes from router child tables
    multicast_fast_skips = fetch_network_diag_topology_expand_children(
        expand_children,
        router_rlocs,
        network_topology_map,
        extaddr_map,
        router_table_by_router_id,
        ipv6_addresses,
        omr_ipv6addr_prefix,
        meshlocal_prefix,
        extaddr_to_rloc,
        checkpoint_filepath,
        child_fetch_fast_mode_default,
        child_fetch_detail_mode_default,
        children_ping_fallback,
        collection_context,
    )
    if multicast_nodes:
        nodes_summary["multicast_fast_skips"] = multicast_fast_skips

    logging.info(
        f"Poll consolidation complete: {len(network_topology_map)} unique devices found in topology map."
    )

    _refresh_response_histories(network_topology_map, collection_context)
    if final_output_path is not None:
        save_topology_to_json_file(
            network_topology_map,
            final_output_path,
            include_otbr_role_evidence=True,
            **({"summary_fields": nodes_summary} if nodes_summary else {}),
        )
    else:
        log_event(
            "collector_summary", source="otbr-cli", command="networkdiag fetch-all",
            stage="final", records=len(network_topology_map), final="not_requested",
            **nodes_summary,
        )

    return network_topology_map


def print_network_diag_topology(topology):
    """Prints the network topology to console in tree format."""
    logging.debug("\n--- Thread Network Topology ---\n")
    for rloc, data in topology.items():
        logging.debug(f"Parent [RLOC: {rloc}] (Ext: {data['extaddr']})")
        logging.debug(
            f"  Thread Stack Version: {data.get('thread_stack_version', 'Unknown')}"
        )

        if data.get("ipv6_addrs"):
            logging.debug(f"  IPv6 Addresses ({len(data['ipv6_addrs'])}):")
            for ipv6 in data["ipv6_addrs"]:
                logging.debug(f"    - {ipv6}")

        if data.get("omr_ipv6_addr"):
            logging.debug(f"  OMR IPv6 Address: {data['omr_ipv6_addr']}")

        if data.get("children"):
            logging.debug(f"  Children ({len(data['children'])}):")
            for child in data["children"]:
                # Validate child is a dict
                if not isinstance(child, dict):
                    logging.warning(
                        f"Child is not a dict: {type(child)}, value: {child}. Skipping.")
                    continue
                logging.debug(
                    f"    - ID: {child.get('id')}, Timeout: {child.get('timeout')}, Link Quality: {child.get('link_quality')}"
                )
                if child.get("mode"):
                    mode = child["mode"]
                    logging.debug(
                        f"      Mode: RxOnWhenIdle={mode.get('rx_on_when_idle')}, DeviceType={mode.get('device_type')}, NetworkData={mode.get('network_data')}"
                    )
            logging.debug(
                f"    Total Children: {data.get('total_children', 0)}")

        if data.get("mac_counters"):
            logging.debug("  MAC Counters:")
            for key, value in sorted(data["mac_counters"].items()):
                logging.debug(f"    {key}: {value}")

        if data.get("mle_counters"):
            logging.debug("  MLE Counters:")
            for key, value in sorted(data["mle_counters"].items()):
                logging.debug(f"    {key}: {value}")

        if data.get("time_statistics"):
            logging.debug("  Time Statistics:")
            time_stats = data["time_statistics"]
            if time_stats:
                total_time = time_stats.get("tracked_time", 0)
                router_pct = (
                    (time_stats.get("router_time", 0) / total_time * 100)
                    if total_time > 0
                    else 0
                )
                child_pct = (
                    (time_stats.get("child_time", 0) / total_time * 100)
                    if total_time > 0
                    else 0
                )
                logging.debug(
                    f"    Tracked: {time_stats.get('tracked_time')}, Router: {time_stats.get('router_time')} ({router_pct:.1f}%), Child: {time_stats.get('child_time')} ({child_pct:.1f}%)"
                )
                logging.debug(
                    f"    Disabled: {time_stats.get('disabled_time')}, Detached: {time_stats.get('detached_time')}, Leader: {time_stats.get('leader_time')}"
                )

        logging.debug("")


def save_topology_to_json_file(
    data,
    filename: str | os.PathLike[str] | None = OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    *,
    checkpoint: bool = False,
    include_otbr_role_evidence: bool = False,
    stage: str | None = None,
    snapshot_metadata: dict | None = None,
    summary_fields: dict | None = None,
    should_write_checkpoint: Callable[[list[dict]], bool] | None = None,
) -> bool | None:
    """Converts dict format to list format and saves to JSON."""
    checkpoint_event = checkpoint or (
        filename is not None and Path(filename).name.endswith(".partial.json")
    )
    event_stage = stage or ("checkpoint" if checkpoint_event else "final")
    filename_key = Path(filename).name.replace(".partial.json", ".json") if filename else ""
    command = {
        OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME: "networkdiag fetch-all",
        OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME: "networkdiag multicast-network",
        OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME: "networkdiag multicast-neighbors",
        OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME: "networkdiag multicast-nodes",
    }.get(filename_key, "networkdiag")
    if filename is None:
        log_event(
            "checkpoint" if checkpoint_event else "write", source="otbr-cli",
            command=command, stage=event_stage,
            output=None, records=len(data), disposition="not_requested",
        )
        return None

    records = data
    network_map = []

    for rloc, data in records.items():
        # Set the order of priority fields in the output JSON for better readability, 
        # with key fields like rloc16, extaddr, device_label at the top, and then the 
        # more detailed fields like mode, ipv6_addrs, children, counters grouped together below. 
        # This way when looking at the JSON output, it's easier to quickly identify the key information 
        # about each node before diving into the more detailed data.
        network_node = {
            "rloc16": rloc,
            "extaddr": data["extaddr"],
            "omr_ipv6_addr": data.get("omr_ipv6_addr"),
            "device_label": data.get("device_label", f"found-{rloc}"),
            "tlv_request_values": data.get(
                "tlv_request_values", data.get("tlvRequestValues")
            ),
            "tlv_response_values": summarize_tlv_response_values(
                data.get("tlv_response_history", data.get("tlvResponseHistory"))
            ),
            "eui64": data.get("eui64"),
            "thread_stack_version": data.get("thread_stack_version", "Unknown"),
            "thread_version": data.get("thread_version", "Unknown"),
            "mode": data.get("mode", {}),
            "ipv6_addrs": data.get("ipv6_addrs", []),
            "type": data.get("type", "Unknown"),
            "role": data.get("role", "Unknown"),
            "isBorderRouter": data.get("isBorderRouter"),
            "is_border_router": data.get("is_border_router"),
            "br": data.get("br"),
            "is_router": data.get("is_router", None),
            "leader": data.get("leader", None),
            "router_id": data.get("router_id"),
            "is_primary_bbr": data.get("is_primary_bbr"),
            "leader_evidence": data.get("leader_evidence"),
            "primary_bbr_evidence": data.get("primary_bbr_evidence"),
            "connectivity": data.get("connectivity", {}),
            "leader_data": data.get("leader_data", {}),
            "vendor_name": data.get("vendor_name"),
            "vendor_model": data.get("vendor_model"),
            "vendor_sw_version": data.get("vendor_sw_version"),
            "route": data.get("route", {}),
            "children": data.get("children", []),
            "total_children": data.get("total_children", 0),
            "mac_counters": data.get("mac_counters", {}),
            "mle_counters": data.get("mle_counters", {}),
            "time_statistics": data.get("time_statistics", {}),
        }
        if data.get("thread_version_decimal") is not None:
            network_node["thread_version_decimal"] = data["thread_version_decimal"]
        if include_otbr_role_evidence:
            if "isReed" in data:
                network_node["isReed"] = data["isReed"]
            if "_merge_conflicts" in data:
                network_node["_merge_conflicts"] = data["_merge_conflicts"]
        for evidence_field in (
            "_error",
            "last_attempt_responded",
            "last_attempt_tlv_detail_level",
            "network_diagnostic_status",
            "reachability",
            "ping",
            "tlv_response_history",
        ):
            if evidence_field in data:
                network_node[evidence_field] = data[evidence_field]

        if not checkpoint:
            network_node["_source_files"] = list(dict.fromkeys([
                *data.get("_source_files", []), Path(filename).name,
            ]))
            if "_merge_conflicts" in data:
                network_node["_merge_conflicts"] = data["_merge_conflicts"]
        if snapshot_metadata is not None:
            network_node.update(snapshot_metadata)
        network_map.append(network_node)

    payload = [
        convert_keys_to_camel_case(
            (
                normalize_otbr_role_record(
                    normalize_input_record(record, source="cli")
                )
                if include_otbr_role_evidence
                else normalize_input_record(record, source="cli")
            )
        )
        for record in network_map
    ]
    has_failures = any(
        isinstance(record, dict)
        and (
            "_error" in record
            or record.get("network_diagnostic_status") == "no-response"
        )
        for record in records.values()
    )
    try:
        if checkpoint:
            if should_write_checkpoint is not None and not should_write_checkpoint(payload):
                log_event("checkpoint", source="otbr-cli", command=command, stage=event_stage,
                          output=str(filename), records=len(payload), disposition="unchanged")
                return False
            written = save_checkpoint_json(
                payload, filename,
                CollectionWriteOutcome.partial(has_usable_data=bool(network_map)),
                writer=save_json_atomic,
            )
        else:
            written = save_final_json(
                payload, filename,
                CollectionWriteOutcome.partial(has_usable_data=bool(network_map))
                if has_failures or (snapshot_metadata is not None and not network_map)
                else CollectionWriteOutcome.complete(),
                writer=save_json_atomic,
            )
    except Exception as exc:
        log_event(
            "checkpoint" if checkpoint_event else "write", source="otbr-cli",
            command=command, stage=event_stage,
            output=str(filename), records=len(payload), disposition="failed",
            error_type=type(exc).__name__,
        )
        raise
    log_event(
        "checkpoint" if checkpoint_event else "write", source="otbr-cli",
        command=command, stage=event_stage,
        output=str(filename), records=len(payload),
        disposition=("written" if written else "skipped_unusable") if checkpoint_event
        else ("saved" if written else "retained_previous"),
    )
    if not checkpoint_event:
        log_event(
            "collector_summary", source="otbr-cli", command=command,
            stage=event_stage, records=len(payload),
            final="saved" if written else "retained_previous",
            **(summary_fields or {}),
        )
    if written:
        logging.info(
            "Successfully exported %d records for topology to %s",
            len(network_map), filename,
        )
        logging.debug(
            "Saved topology data into %s as JSON:\n%s",
            filename, json.dumps(network_map, indent=4),
        )
    return written


def main_multicast_network(argv: Sequence[str] | None = None) -> int:
    """Entry point for multicast-network subcommand (ff03::1)."""

    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s"
    )

    logging.info(
        "Initiating Thread Network Topology Scan (Multicast Network)...\n")

    parser = argparse.ArgumentParser(
        description="Thread Network Diagnostic Topology – Multicast Network (ff03::1)"
    )
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    args = parser.parse_args(argv)
    td_data_dir = resolve_data_dir(data_dir=args.datadir)

    # Load extaddr to device label mapping from JSON file
    extaddr_json_filename = data_file_path(
        EXTADDR_DEVICE_LABEL_MAP_FILENAME, td_data_dir
    )
    if os.path.exists(extaddr_json_filename):
        extaddr_map = load_extaddr_device_label_map(extaddr_json_filename)
    else:
        extaddr_map = {}

    thread_network_info = util_network.fetch_thread_network_info()

    # Get all active routers (potential parents)
    router_table_data = fetch_and_parse_router_table(extaddr_map)
    primary_bbr_observation = _collect_primary_bbr_observation()

    # Build a dict of router_table_data indexed by router_id
    router_table_by_router_id = {router.get(
        "router_id"): router for router in router_table_data if router.get("router_id") is not None}

    checkpoint_filename = create_checkpoint_filename(
        OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME
    )
    checkpoint_filepath = data_file_path(checkpoint_filename, td_data_dir)

    # Get the multicast topology data
    save_json_filename = data_file_path(
        OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME, td_data_dir
    )
    data = fetch_network_diag_topology_multicast_network(
        extaddr_map,
        thread_network_info,
        router_table_by_router_id,
        primary_bbr_observation,
        checkpoint_filepath=checkpoint_filepath,
        final_output_path=save_json_filename,
    )

    # Print the topology in tree format to console
    print_network_diag_topology(data)

    # Print the raw topology dictionary as JSON to console for debugging
    logging.debug(json.dumps(data, indent=4))

    return 0


def main_multicast_neighbors(argv: Sequence[str] | None = None) -> int:
    """Entry point for multicast-neighbors subcommand (ff02::1)."""

    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s"
    )

    logging.info(
        "Initiating Thread Network Topology Scan (Multicast Neighbors)...\n")

    parser = argparse.ArgumentParser(
        description="Thread Network Diagnostic Topology – Multicast Neighbors (ff02::1)"
    )
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    args = parser.parse_args(argv)
    td_data_dir = resolve_data_dir(data_dir=args.datadir)

    # Load extaddr to device label mapping from JSON file
    extaddr_json_filename = data_file_path(
        EXTADDR_DEVICE_LABEL_MAP_FILENAME, td_data_dir
    )
    if os.path.exists(extaddr_json_filename):
        extaddr_map = load_extaddr_device_label_map(extaddr_json_filename)
    else:
        extaddr_map = {}

    preflight_started_at = time.monotonic()
    preflight_returned = False
    log_event(
        "step_start", source="otbr-cli", command="networkdiag multicast-neighbors",
        stage="preflight", step="thread-network-info", current=1, total=1,
    )
    try:
        thread_network_info = util_network.fetch_thread_network_info()
        preflight_returned = True
    finally:
        error = None if preflight_returned else sys.exc_info()[1]
        log_event(
            "step_end", source="otbr-cli", command="networkdiag multicast-neighbors",
            stage="preflight", step="thread-network-info", current=1, total=1,
            state="returned" if preflight_returned else "raised",
            elapsed_s=max(0.0, time.monotonic() - preflight_started_at),
            error_type=type(error).__name__ if error is not None else None,
            reason_code=(
                "invalid-prefix-output"
                if isinstance(error, util_network.PrefixFetchError) else None
            ),
        )

    # Get all active routers (potential parents)
    router_table_data = fetch_and_parse_router_table(extaddr_map)
    primary_bbr_observation = _collect_primary_bbr_observation()

    # Build a dict of router_table_data indexed by router_id
    router_table_by_router_id = {router.get(
        "router_id"): router for router in router_table_data if router.get("router_id") is not None}

    checkpoint_filename = create_checkpoint_filename(
        OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME
    )
    checkpoint_filepath = data_file_path(checkpoint_filename, td_data_dir)

    # Get the multicast topology data
    save_json_filename = data_file_path(
        OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME, td_data_dir
    )
    data = fetch_network_diag_topology_multicast_neighbors(
        extaddr_map,
        thread_network_info,
        router_table_by_router_id,
        primary_bbr_observation,
        checkpoint_filepath=checkpoint_filepath,
        final_output_path=save_json_filename,
    )

    # Print the topology in tree format to console
    logging.debug("Final multicast neighbors topology data structure:\n%s", json.dumps(
        data, indent=4))
    print_network_diag_topology(data)

    # Print the raw topology dictionary as JSON to console for debugging
    logging.debug("Raw multicast neighbors topology data as JSON:\n%s",
                  json.dumps(data, indent=4))

    return 0


def main_multicast_nodes(argv: Sequence[str] | None = None) -> int:
    """Entry point for the verified All Thread Nodes multicast group."""
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s"
    )
    parser = argparse.ArgumentParser(description="Query the verified All Thread Nodes multicast group (ff33)")
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    td_data_dir = resolve_data_dir(data_dir=parser.parse_args(argv).datadir)
    filename = OTBR_CLI_NETWORKDIAG_MULTICAST_NODES_FILENAME
    command = "networkdiag multicast-nodes"
    started = time.monotonic()
    log_event("step_start", source="otbr-cli", command=command,
              stage="preflight", step="thread-network-info", current=1, total=1)
    try:
        thread_network_info = util_network.fetch_thread_network_info()
    except ValueError as exc:
        log_event("step_end", source="otbr-cli", command=command,
                  stage="preflight", step="thread-network-info", current=1, total=1,
                  state="raised", elapsed_s=time.monotonic() - started,
                  reason_code="group-unresolved", error_type=type(exc).__name__)
        logging.error("Cannot verify the All Thread Nodes group: %s", exc)
        return 5
    log_event("step_end", source="otbr-cli", command=command,
              stage="preflight", step="thread-network-info", current=1, total=1,
              state="returned", elapsed_s=time.monotonic() - started)

    label_path = data_file_path(EXTADDR_DEVICE_LABEL_MAP_FILENAME, td_data_dir)
    extaddr_map = load_extaddr_device_label_map(label_path) if os.path.exists(label_path) else {}
    routers = fetch_and_parse_router_table(extaddr_map)
    router_table_by_router_id = {
        router["router_id"]: router for router in routers if router.get("router_id") is not None
    }
    try:
        data = fetch_network_diag_topology_multicast_nodes(
            extaddr_map, thread_network_info, router_table_by_router_id,
            checkpoint_filepath=data_file_path(create_checkpoint_filename(filename), td_data_dir),
            final_output_path=data_file_path(filename, td_data_dir),
        )
    except util_network.PrefixFetchError as exc:
        logging.error("Cannot verify the All Thread Nodes group: %s", exc)
        return 5
    print_network_diag_topology(data)
    return 0


def add_multicast_nodes_options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--multicast-nodes", action="store_true", default=True,
        help="Also query the verified All Thread Nodes multicast group (ff33; default)",
    )
    group.add_argument(
        "--no-multicast-nodes", dest="multicast_nodes", action="store_false",
        help="Skip the All Thread Nodes multicast stage",
    )


def main_fetch_all(argv: Sequence[str] | None = None) -> int:
    """Main entry point with optional command-line arguments."""

    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] %(levelname)s: %(message)s"
    )

    parser = argparse.ArgumentParser(
        description="Thread Network Diagnostic Topology")
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    children_group = parser.add_mutually_exclusive_group()
    children_group.add_argument(
        "-c",
        "--children",
        dest="expand_children",
        action="store_true",
        default=True,
        help="Expand and include child nodes in the topology map (default)",
    )
    children_group.add_argument(
        "-cno",
        "--children-no",
        dest="expand_children",
        action="store_false",
        help="Do not expand child nodes in the topology map",
    )

    child_fast_group = parser.add_mutually_exclusive_group()
    child_fast_group.add_argument(
        "-cff",
        "--children-fetch-fast",
        dest="child_fetch_fast_mode_default",
        action="store_true",
        default=True,
        help="Enable fast child fetching with basic TLVs (default)",
    )
    child_fast_group.add_argument(
        "-cffno",
        "--children-fetch-fast-no",
        dest="child_fetch_fast_mode_default",
        action="store_false",
        help="Disable fast child fetching with basic TLVs",
    )

    child_detail_group = parser.add_mutually_exclusive_group()
    child_detail_group.add_argument(
        "-cfd",
        "--children-fetch-detail",
        dest="child_fetch_detail_mode_default",
        action="store_true",
        default=False,
        help="Enable detailed child fetching with higher TLV coverage",
    )
    child_detail_group.add_argument(
        "-cfdno",
        "--children-fetch-detail-no",
        dest="child_fetch_detail_mode_default",
        action="store_false",
        help="Disable detailed child fetching",
    )
    parser.add_argument(
        "--children-ping-fallback",
        action="store_true",
        default=False,
        help="Ping a child once after all enabled diagnostic policies receive no response",
    )
    add_multicast_nodes_options(parser)

    args = parser.parse_args(argv)
    td_data_dir = resolve_data_dir(data_dir=args.datadir)

    # Load extaddr to nodename mapping from JSON file
    extaddr_json_filename = data_file_path(
        EXTADDR_DEVICE_LABEL_MAP_FILENAME, td_data_dir
    )

    # Check if file exists before parsing
    if os.path.exists(extaddr_json_filename):
        extaddr_map = load_extaddr_device_label_map(extaddr_json_filename)
    else:
        extaddr_map = {}

    try:
        thread_network_info = util_network.fetch_thread_network_info()

        expand_children = args.expand_children
        logging.info(f"Expand children is set to {expand_children}")

        save_json_filepath = data_file_path(
            OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, td_data_dir
        )
        checkpoint_filepath = data_file_path(
            create_checkpoint_filename(OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME),
            td_data_dir,
        )

        # Get the networkdiagnostic topology data
        networkdiagnostic_topology_data = fetch_network_diag_topology(
            extaddr_map,
            thread_network_info,
            expand_children=expand_children,
            td_data_dir=td_data_dir,
            child_fetch_fast_mode_default=args.child_fetch_fast_mode_default,
            child_fetch_detail_mode_default=args.child_fetch_detail_mode_default,
            children_ping_fallback=args.children_ping_fallback,
            checkpoint_filepath=checkpoint_filepath,
            final_output_path=save_json_filepath,
            multicast_nodes=args.multicast_nodes,
        )

        # print the topology in tree format to console
        print_network_diag_topology(networkdiagnostic_topology_data)

        # Print the raw topology dictionary as JSON to console for debugging
        logging.debug("Raw topology data as JSON:\n%s", json.dumps(
            networkdiagnostic_topology_data, indent=4))
        return 0
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        logging.error(
            f"Invalid payload while collecting networkdiag-topology: {exc}")
        return 5
    except Exception as exc:
        import traceback
        logging.error(
            f"Runtime failure while collecting networkdiag-topology: {exc}")
        logging.error(f"Traceback: {traceback.format_exc()}")
        return 3


def main(argv: Sequence[str] | None = None) -> int:
    """Dispatch a networkdiag subcommand to its collector entry point."""

    parser = argparse.ArgumentParser(
        description="Thread Network Diagnostic Topology"
    )
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    subparsers = parser.add_subparsers(dest="networkdiag_command")
    subparsers.add_parser(
        "fetch-all",
        help="Scan and poll networkdiag topology (unicast, router-by-router)",
        add_help=False,
    )
    subparsers.add_parser(
        "multicast-network",
        help="Scan networkdiag topology via multicast to all Thread devices (ff03::1)",
        add_help=False,
    )
    subparsers.add_parser(
        "multicast-neighbors",
        help="Scan networkdiag topology via multicast to one-hop neighbors (ff02::1)",
        add_help=False,
    )
    subparsers.add_parser(
        "multicast-nodes",
        help="Query the verified All Thread Nodes multicast group (ff33)",
        add_help=False,
    )

    args, command_argv = parser.parse_known_args(argv)
    if args.datadir is not None:
        command_argv = ["--datadir", args.datadir] + command_argv
    if args.networkdiag_command == "fetch-all":
        return main_fetch_all(command_argv)
    if args.networkdiag_command == "multicast-network":
        return main_multicast_network(command_argv)
    if args.networkdiag_command == "multicast-neighbors":
        return main_multicast_neighbors(command_argv)
    if args.networkdiag_command == "multicast-nodes":
        return main_multicast_nodes(command_argv)

    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
