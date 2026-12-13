from __future__ import annotations

import argparse
from collections import Counter
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, Callable, Sequence

from otbr_restapi_util import (
    ActionTimingPolicy,
    BASIC_DIAGNOSTIC_TLVS,
    CHILD_DIAGNOSTIC_TIMING_POLICY,
    DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
    DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
    DestinationType,
    FULL_DIAGNOSTIC_TLVS,
    MINIMAL_DIAGNOSTIC_TLVS,
    MULTICAST_DIAGNOSTIC_TLV_LADDER,
    MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS,
    MULTICAST_HYBRID_FF03_LEVELS,
    MULTICAST_HYBRID_ROUTER_MIN_TLVS,
    MulticastLevelResult,
    MulticastCoverage,
    MulticastScope,
    RECOMMENDED_DIAGNOSTIC_TLVS,
    RLOC_EXPANSION_PROGRESS_PREFIX,
    OTBRActionError,
    OTBRActionFailedError,
    OTBRActionTimeoutError,
    OTBRClientError,
    OTBRInvalidResponseError,
    OTBRRestApiClient,
    OTBRUsageError,
    build_all_thread_nodes_group,
    build_multicast_coverage,
    build_prior_child_rloc_owners,
    collection_outcome_path as _diagnostic_outcome_path,
    emit_rest_command_output,
    emit_rest_observed_output,
    exit_code_for_rest_exception,
    merge_multicast_ladder_results,
    normalize_multicast_mesh_local_prefix,
    write_rest_collection_outcome as _write_guard_affected_outcome,
)
from td_const import (
    OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF03_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF03_OUTCOME_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF33_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF33_OUTCOME_FILENAME,
    TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS,
)
from td_json_key_normalizer import convert_keys_to_camel_case
from td_device_fields import normalize_input_record
from otbr_role_evidence import normalize_otbr_role_record
from td_record_merge import append_merge_conflict
from td_logging import format_event, log_event, redact_sensitive_text
from otbr_restapi_outcomes import diagnostic_outcome_views
from td_collection_outcomes import log_outcome_summary
from td_restapi_diagnostic_recovery import (
    REST_DIAGNOSTIC_RECOVERY_VERSION,
    _diagnostic_identity_view,
    _usable_ext_address,
)
from util_data import (
    CollectionWriteOutcome,
    create_checkpoint_filename,
    save_checkpoint_json,
    save_json_atomic,
)
from util_mac_counters import derive_rest_mac_counter_metrics
import util_network

_MEDIUM_DIAGNOSTIC_TLVS: list[str] = [
    t for t in RECOMMENDED_DIAGNOSTIC_TLVS if t not in {"threadStackVersion", "mleCounters"}
]


def enrich_mac_counters(mac: dict[str, Any]) -> None:
    mac.update(derive_rest_mac_counter_metrics(mac))


def _apply_mac_enrichment(diagnostics: list[Any]) -> list[Any]:
    for record in diagnostics:
        if not isinstance(record, dict):
            continue
        mac = record.get("macCounters")
        if isinstance(mac, dict):
            enrich_mac_counters(mac)
    return diagnostics


def enrich_time_statistics(record: dict[str, Any]) -> None:
    """Enrich a diagnostic record with normalized time_statistics metrics.

    OTBR REST diagnostics expose role-time counters under mleCounters. This
    function derives the same time_statistics fields used by
    parse_time_statistics() for cross-tool consistency.
    """
    stats = record.get("time_statistics")
    if isinstance(stats, dict):
        tracked_time = stats.get("tracked_time", 0)
        disabled_time = stats.get("disabled_time", 0)
        detached_time = stats.get("detached_time", 0)
        child_time = stats.get("child_time", 0)
        router_time = stats.get("router_time", 0)
        leader_time = stats.get("leader_time", 0)
    else:
        time_stats = record.get("timeStatistics")
        if isinstance(time_stats, dict):
            tracked_time = time_stats.get("trackedTime", 0)
            disabled_time = time_stats.get("disabledTime", 0)
            detached_time = time_stats.get("detachedTime", 0)
            child_time = time_stats.get("childTime", 0)
            router_time = time_stats.get("routerTime", 0)
            leader_time = time_stats.get("leaderTime", 0)
        else:
            mle = record.get("mleCounters")
            if not isinstance(mle, dict):
                return
            tracked_time = mle.get("totalTrackingTime", 0)
            disabled_time = mle.get("radioDisabledTime", 0)
            detached_time = mle.get("detachedRoleTime", 0)
            child_time = mle.get("childRoleTime", 0)
            router_time = mle.get("routerRoleTime", 0)
            leader_time = mle.get("leaderRoleTime", 0)

        stats = {
            "tracked_time": tracked_time,
            "disabled_time": disabled_time,
            "detached_time": detached_time,
            "child_time": child_time,
            "router_time": router_time,
            "leader_time": leader_time,
        }
        record["time_statistics"] = stats

    if not isinstance(tracked_time, (int, float)) or tracked_time <= 0:
        return

    detached_disabled_time = detached_time + disabled_time
    stats["detached_disabled_time"] = detached_disabled_time
    stats["detached_disabled_pct"] = round((detached_disabled_time / tracked_time) * 100, 1)
    stats["router_pct"] = round((router_time / tracked_time) * 100, 1)
    stats["child_pct"] = round((child_time / tracked_time) * 100, 1)
    stats["leader_pct"] = round((leader_time / tracked_time) * 100, 1)
    stats["disabled_pct"] = round((disabled_time / tracked_time) * 100, 1)
    stats["detached_pct"] = round((detached_time / tracked_time) * 100, 1)


def _apply_time_stats_enrichment(diagnostics: list[Any]) -> list[Any]:
    """Apply enrich_time_statistics in-place to each diagnostic record."""
    for record in diagnostics:
        if not isinstance(record, dict):
            continue
        enrich_time_statistics(record)
    return diagnostics


def enrich_border_router(record: dict[str, Any]) -> None:
    normalized = normalize_input_record(record, source="rest")
    record.clear()
    record.update(normalized)

    rloc16 = record.get("rloc16")
    if isinstance(rloc16, str):
        try:
            rloc16 = int(rloc16, 16)
        except ValueError:
            rloc16 = None
    if type(rloc16) is int and util_network.is_router(rloc16):
        if type(record.get("isRouter")) is bool:
            if record["isRouter"] is False:
                append_merge_conflict(record, "isRouter", False, True)
        else:
            record["isRouter"] = True
        if record.get("role"):
            if record["role"] != "router":
                append_merge_conflict(record, "role", record["role"], "router")
        else:
            record["role"] = "router"

    addrs = record.get("ipv6Addresses")
    if not isinstance(addrs, list):
        return

    # isBorderRouter - check for presence of border router indicators in IPv6 addresses (e.g., "br" or "border-router" in address labels or types)
    is_border_router = util_network.is_border_router_from_ipv6_addrs(addrs)
    if is_border_router is True:
        if record.get("isBorderRouter") is False:
            append_merge_conflict(record, "isBorderRouter", False, True)
        record["isBorderRouter"] = True
        record["role"] = "border router"

    
def _apply_border_router_enrichment(diagnostics: list[Any]) -> list[Any]:
    """Apply enrich_border_router in-place to each diagnostic record."""
    for record in diagnostics:
        if not isinstance(record, dict):
            continue
        enrich_border_router(record)
    return diagnostics


def _apply_role_evidence_normalization(
    diagnostics: list[Any], *, include_otbr_reed: bool = False
) -> list[Any]:
    for index, record in enumerate(diagnostics):
        if isinstance(record, dict):
            normalized = normalize_input_record(record, source="rest")
            diagnostics[index] = (
                normalize_otbr_role_record(normalized)
                if include_otbr_reed else normalized
            )
    return diagnostics

_SOURCE = "otbr-restapi"
_DIAGNOSTICS_COMMAND = "diagnostics fetch-all"
_MULTICAST_COMMAND = "diagnostics multicast"
MULTICAST_OUTPUT_FILES = {
    "ff03": (OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF03_FILENAME,
             OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF03_OUTCOME_FILENAME),
    "ff33": (OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF33_FILENAME,
             OTBR_RESTAPI_DIAGNOSTICS_MULTICAST_FF33_OUTCOME_FILENAME),
}


@dataclass(frozen=True)
class MulticastCommandResult:
    payload: dict[str, Any]
    exit_code: int
    summary: str


def _safe_legacy_field(value: object) -> str:
    return json.dumps(redact_sensitive_text(str(value)), ensure_ascii=True)


def make_progress_fn(
    total: int, enabled: bool, *, command: str = _DIAGNOSTICS_COMMAND,
    stage: str = "initial", expansion_stage: str | None = "expansion",
):
    if not enabled or total == 0:
        return None

    def _cb(count: int, total_: int, device_id: object, elapsed: float, status: str) -> None:
        actual_stage = (
            expansion_stage if expansion_stage is not None
            and isinstance(device_id, str)
            and device_id.startswith(RLOC_EXPANSION_PROGRESS_PREFIX)
            else stage
        )
        print(format_event(
            "target_progress", source=_SOURCE, command=command, stage=actual_stage,
            progress=f"[{count}/{total_}]", current=count, total=total_,
            target=device_id if isinstance(device_id, str) else str(device_id),
            status=status,
            elapsed_s=round(elapsed, 3),
        ), file=sys.stderr)

    return _cb


def make_batch_progress_fns(
    total: int, enabled: bool, *, command: str, stage: str,
    expansion_stage: str | None = None,
):
    progress = make_progress_fn(
        total, enabled, command=command, stage=stage,
        expansion_stage=expansion_stage,
    )
    if progress is None:
        return None, None
    rejected = 0

    def on_rejected(target: object, elapsed: float, status: str) -> None:
        nonlocal rejected
        rejected += 1
        progress(rejected, total, target, elapsed, status)

    def on_progress(
        index: int, normalized_total: int, target: object, elapsed: float,
        status: str,
    ) -> None:
        if expansion_stage is not None and isinstance(target, str) and target.startswith(RLOC_EXPANSION_PROGRESS_PREFIX):
            progress(index, normalized_total, target, elapsed, status)
        else:
            progress(index + rejected, total, target, elapsed, status)

    return on_progress, on_rejected


def _parse_typed_values(values: Sequence[str]) -> list[str | int]:
    parsed: list[str | int] = []
    for value in values:
        try:
            parsed.append(int(value))
        except ValueError:
            parsed.append(value)
    return parsed


def resolve_types(args: argparse.Namespace) -> list[str | int]:
    preset = getattr(args, "preset", None)
    if preset == "recommended":
        return list(RECOMMENDED_DIAGNOSTIC_TLVS)
    if preset == "full":
        return list(FULL_DIAGNOSTIC_TLVS)
    if preset == "minimal":
        return list(MINIMAL_DIAGNOSTIC_TLVS)
    if preset == "basic":
        return list(BASIC_DIAGNOSTIC_TLVS)
    types_raw = getattr(args, "types", None)
    if types_raw:
        return _parse_typed_values(types_raw)
    return list(RECOMMENDED_DIAGNOSTIC_TLVS)


def resolve_fallback_types(args: argparse.Namespace) -> list[str | int] | None:
    if getattr(args, "no_fallback", False):
        return None
    preset = getattr(args, "fallback_preset", None)
    if preset is None:
        return None
    if preset == "medium":
        return list(_MEDIUM_DIAGNOSTIC_TLVS)
    if preset == "basic":
        return list(BASIC_DIAGNOSTIC_TLVS)
    return list(MINIMAL_DIAGNOSTIC_TLVS)


def use_progressive_fallback(args: argparse.Namespace) -> bool:
    return (
        not getattr(args, "no_fallback", False)
        and getattr(args, "fallback_preset", None) is None
        and getattr(args, "types", None) is None
        and getattr(args, "preset", None) in (None, "recommended")
    )


def resolve_child_collection_options(args: argparse.Namespace) -> dict[str, Any]:
    fast_setting = getattr(args, "children_fetch_fast", None)
    detail_setting = getattr(args, "children_fetch_detail", None)
    custom_policy = (
        getattr(args, "types", None) is not None
        or getattr(args, "preset", None) not in (None, "recommended")
        or getattr(args, "fallback_preset", None) is not None
    )
    if (fast_setting is not None or detail_setting is not None) and custom_policy:
        raise OTBRUsageError(
            "Child pass controls apply only to the default/recommended diagnostic policy; "
            "do not combine them with --types, a non-recommended --preset, or --fallback-preset"
        )
    if getattr(args, "no_basic_fallback", False) and custom_policy:
        raise OTBRUsageError(
            "--no-basic-fallback applies only to the default/recommended diagnostic policy"
        )

    task_timeout = getattr(
        args, "task_timeout", DIAGNOSTICS_DEFAULT_TASK_TIMEOUT
    )
    poll_interval = getattr(
        args, "poll_interval", DIAGNOSTICS_DEFAULT_POLL_INTERVAL
    )
    poll_timeout = getattr(args, "poll_timeout", None)
    ActionTimingPolicy.resolve(
        task_timeout=task_timeout,
        poll_interval=poll_interval,
        poll_timeout=poll_timeout,
    )
    child_task_timeout = getattr(
        args,
        "child_task_timeout",
        CHILD_DIAGNOSTIC_TIMING_POLICY.task_timeout,
    )
    child_timing = ActionTimingPolicy.resolve(
        task_timeout=child_task_timeout,
        poll_interval=poll_interval,
        poll_timeout=getattr(args, "child_poll_timeout", None),
    )
    return {
        "policy": "legacy" if custom_policy else "mode-aware",
        "fast": True if fast_setting is None else fast_setting,
        "detail": False if detail_setting is None else detail_setting,
        "retry_enabled": not getattr(args, "no_fallback", False),
        "task_timeout": child_task_timeout,
        "poll_timeout": child_timing.poll_timeout,
    }


def fetch_device_with_fallback(
    client: OTBRRestApiClient,
    device_id: str,
    primary_types: list[str | int],
    fallback_types: list[str | int] | None,
    *,
    destination_type: str,
    task_timeout: int,
    poll_interval: float,
    poll_timeout: float,
    raw: object,
) -> Any:
    try:
        return client.fetch_device_diagnostics(
            device_id,
            types=primary_types,
            destination_type=destination_type,
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raw=raw,
        )
    except (OTBRActionFailedError, OTBRActionTimeoutError):
        if not fallback_types:
            raise
        logging.warning(
            "Device %s failed with primary TLVs; retrying with fallback preset",
            device_id,
        )
        return client.fetch_device_diagnostics(
            device_id,
            types=fallback_types,
            destination_type=destination_type,
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raw=raw,
        )


def fetch_all_with_fallback(
    client: OTBRRestApiClient,
    device_ids: list[str],
    primary_types: list[str | int],
    fallback_types: list[str | int] | None,
    *,
    destination_type: str,
    task_timeout: int,
    poll_interval: float,
    poll_timeout: float,
    raw: object,
    on_progress=None,
    on_checkpoint=None,
) -> list[Any]:
    results: list[Any] = []
    total = len(device_ids)
    for idx, device_id in enumerate(device_ids, start=1):
        t_start = time.monotonic()
        status = "completed"
        try:
            diag = fetch_device_with_fallback(
                client,
                device_id,
                primary_types,
                fallback_types,
                destination_type=destination_type,
                task_timeout=task_timeout,
                poll_interval=poll_interval,
                poll_timeout=poll_timeout,
                raw=raw,
            )
            results.append(diag)
        except (OTBRActionFailedError, OTBRActionTimeoutError, OTBRInvalidResponseError) as exc:
            status = "skipped"
            logging.warning("Skipping device %s: %s", device_id, exc)
        elapsed = time.monotonic() - t_start
        if on_progress is not None:
            on_progress(idx, total, device_id, elapsed, status)
        if on_checkpoint is not None:
            on_checkpoint(results, idx, total, device_id, status)
    return results


def _checkpoint_payload(payload: Any) -> Any:
    def normalize_rows(rows: list[Any]) -> list[Any]:
        return [
            normalize_input_record(record, source="rest") if isinstance(record, dict) else record
            for record in rows
        ]

    if isinstance(payload, list):
        payload = normalize_rows(payload)
    elif isinstance(payload, dict) and isinstance(payload.get("items"), list):
        payload = {**payload, "items": normalize_rows(payload["items"])}
    return convert_keys_to_camel_case(payload)


def _write_checkpoint_best_effort(
    payload: Any,
    checkpoint_path: Path,
    command_name: str,
    stage: str,
    *,
    raw: bool = False,
    allow_empty: bool = False,
    should_write: Callable[[Any], bool] | None = None,
) -> bool:
    try:
        payload_to_save = payload if raw else _checkpoint_payload(payload)
        if should_write is not None and not should_write(payload_to_save):
            log_event("checkpoint", source=_SOURCE, command=command_name, stage=stage,
                      output=str(checkpoint_path), records=len(payload), disposition="unchanged")
            return False
        written = save_checkpoint_json(
            payload_to_save,
            checkpoint_path,
            CollectionWriteOutcome.partial(has_usable_data=bool(payload) or allow_empty),
            writer=save_json_atomic,
        )
        if written:
            logging.info(
                "event=checkpoint_write command=%s checkpoint_file=%s records=%d stage=%s",
                _safe_legacy_field(command_name),
                _safe_legacy_field(checkpoint_path),
                len(payload) if isinstance(payload, list) else 0,
                _safe_legacy_field(stage),
            )
        log_event(
            "checkpoint", source=_SOURCE, command=command_name, stage=stage,
            output=str(checkpoint_path),
            records=len(payload) if isinstance(payload, list) else (
                len(payload["items"]) if isinstance(payload, dict)
                and isinstance(payload.get("items"), list) else 0
            ),
            disposition="written" if written else "skipped_unusable",
        )
        return written
    except (OSError, ValueError, TypeError) as exc:
        log_event(
            "checkpoint", source=_SOURCE, command=command_name, stage=stage,
            output=str(checkpoint_path),
            records=len(payload) if isinstance(payload, list) else 0,
            disposition="failed", error_type=type(exc).__name__,
        )
        logging.warning(
            "event=checkpoint_write_failed command=%s checkpoint_file=%s error_type=%s error=%s action=continue_best_effort",
            _safe_legacy_field(command_name),
            _safe_legacy_field(checkpoint_path),
            type(exc).__name__,
            _safe_legacy_field(exc),
        )
        return False


class _DiagnosticCheckpointOverlay:
    def __init__(
        self, prepare_live: Callable[[list[Any]], None], path: Path | None, command: str,
        *, raw: bool, device_ids: Sequence[str] | None = None,
    ) -> None:
        self._prepare_live = prepare_live
        self._path = path
        self._command = command
        self._raw = raw
        self._selected = {_usable_ext_address(value) for value in device_ids} if device_ids else None
        self._seed: dict[str, Any] = {}
        self._results: list[Any] = []
        self._identity_by_index: dict[int, tuple[str, Any]] = {}
        self._active = False
        self._fingerprint: bytes | None = None
        self._published: set[str] = set()
        self._withdrawals: set[str] = set()

    def seed(self, coverage: MulticastCoverage, stage: str) -> None:
        if self._path is None or self._raw:
            return
        for address in coverage.conflicted.intersection(self._seed):
            del self._seed[address]
            self._withdrawals.add(address)
        fresh = {
            address: deepcopy(coverage.item(record))
            for address, record in coverage.records.items()
            if address not in coverage.conflicted
            and (self._selected is None or address in self._selected)
        }
        prepared = list(fresh.values())
        self._prepare_live(prepared)
        self._seed.update(zip(fresh, prepared))
        self._active = self._active or bool(self._seed)
        if self._active:
            self._write_overlay(stage)

    def write(self, results: list[Any], stage: str) -> None:
        if self._path is None:
            return
        self._prepare_live(results)
        if not self._active:
            _write_checkpoint_best_effort(results, self._path, self._command, stage, raw=self._raw)
            return
        self._results = results
        self._write_overlay(stage)

    def _write_overlay(self, stage: str) -> None:
        if self._path is None:
            return
        rows: dict[str | int, Any] = {**deepcopy(self._seed)}
        identities: dict[int, tuple[str, Any]] = {}
        for index, result in enumerate(deepcopy(self._results)):
            view = _diagnostic_identity_view(result)
            address = _usable_ext_address(view.get("extAddress"))
            rloc = view.get("rloc16")
            prior = self._identity_by_index.get(index)
            if address is None and prior is not None and isinstance(view, dict):
                address, prior_rloc = prior
                view["extAddress"] = address
                if rloc is None and prior_rloc is not None:
                    view["rloc16"] = rloc = prior_rloc
            if address is not None:
                identities[index] = (address, rloc)
            rows[index if address is None else address] = result

        payload = list(rows.values())
        addresses = {address for address in rows if isinstance(address, str)}
        withdrawn = (self._withdrawals & self._published) - addresses
        fingerprint: bytes | None = None

        def should_write(prepared: Any) -> bool:
            nonlocal fingerprint
            fingerprint = hashlib.sha256(json.dumps(prepared, sort_keys=True).encode()).digest()
            return fingerprint != self._fingerprint

        written = _write_checkpoint_best_effort(
            payload, self._path, self._command, stage,
            allow_empty=bool(withdrawn), should_write=should_write,
        )
        if written or (fingerprint is not None and fingerprint == self._fingerprint):
            self._identity_by_index = identities
        if written:
            self._fingerprint = fingerprint
            self._published = addresses
            if withdrawn:
                log_event("checkpoint", source=_SOURCE, command=self._command, stage=stage,
                          output=str(self._path), records=len(withdrawn), disposition="withdrawn")
                logging.debug("Withdrawn conflicting multicast addresses: %s", sorted(withdrawn))
            self._withdrawals.clear()


def _has_unresolved_iid_skip(outcome: dict[str, Any]) -> bool:
    return any(
        isinstance(result, dict)
        and result.get("skipReasonCode") == "unresolved_mesh_local_iid"
        and result.get("status") != "completed"
        for result in outcome.get("deviceResults", [])
    )


def _log_diagnostic_facts(
    outcome: dict[str, Any], *, command: str = _DIAGNOSTICS_COMMAND,
    stage_prefix: str = "",
) -> None:
    results = outcome.get("deviceResults")
    if not isinstance(results, list):
        log_event(
            "collector_summary", source=_SOURCE, command=command,
            stage=f"{stage_prefix}initial", terminal_results="unavailable",
        )
        log_outcome_summary(
            None, source=_SOURCE, command=command, stage=f"{stage_prefix}initial",
            status_phase="initial",
        )
        return
    log_event(
        "collector_summary", source=_SOURCE, command=command,
        stage=f"{stage_prefix}initial", input=outcome.get("inputCount", "unavailable"),
        normalized=outcome.get("queriedCount", "unavailable"),
        attempted=outcome.get("attemptedCount", "unavailable"),
        terminal_results=len(results),
    )
    for name, population in diagnostic_outcome_views(
        outcome, command=command, stage_prefix=stage_prefix,
    ).items():
        for view in population:
            log_event(
                "target_outcome", source=view.source, command=view.command,
                stage=view.stage, **view.event_fields(),
            )
        available = True
        if name == "expansion":
            expanded = outcome.get("childrenExpansion")
            if not isinstance(expanded, dict):
                continue
            available = isinstance(expanded.get("results"), list)
        elif name == "effective":
            recovered = outcome.get("diagnosticRecovery")
            available = (
                isinstance(recovered, dict)
                and recovered.get("contractVersion") == REST_DIAGNOSTIC_RECOVERY_VERSION
                and isinstance(recovered.get("devices"), list)
            )
        for phase in (("initial", "effective") if name == "expansion" else (
            "initial" if name == "initial" else "effective",
        )):
            log_outcome_summary(
                population if available else None, source=_SOURCE,
                command=command, stage=f"{stage_prefix}{name}", status_phase=phase,
            )
    for record in results:
        if isinstance(record, dict):
            log_event(
                "target_result", source=_SOURCE, command=command,
                stage=f"{stage_prefix}initial", target=record.get("deviceId"),
                status=record.get("originalStatus", record.get("status", "unavailable")),
            )
    expansion = outcome.get("childrenExpansion")
    if isinstance(expansion, dict):
        records = expansion.get("results")
        log_event(
            "expansion_summary", source=_SOURCE, command=command,
            stage=f"{stage_prefix}expansion", parents=expansion.get("parentCount", "unavailable"),
            targets=expansion.get("targetCount", "unavailable"),
            attempted=expansion.get("attemptedCount", "unavailable"),
            terminal_results=len(records) if isinstance(records, list) else "unavailable",
        )
        for record in records if isinstance(records, list) else []:
            if isinstance(record, dict):
                log_event(
                    "target_result", source=_SOURCE, command=command,
                    stage=f"{stage_prefix}expansion", target=record.get("destination"),
                    status=record.get("status", "unavailable"),
                    effective_status=record.get("effectiveStatus", record.get("status", "unavailable")),
                )
    recovery = outcome.get("diagnosticRecovery")
    if isinstance(recovery, dict) and isinstance(recovery.get("devices"), list):
        from td_restapi_mesh_evidence import extended_address

        details = recovery["devices"]
        counts = Counter(
            extended_address(item.get("extAddress"))
            for item in details if isinstance(item, dict)
        )
        base_counts = Counter(
            extended_address(item.get("deviceId"))
            for item in results if isinstance(item, dict)
        )
        correlated = sum(
            1 for key, count in counts.items()
            if key is not None and count == 1 and base_counts[key] == 1
        )
        ambiguous = sum(
            count for key, count in base_counts.items()
            if key is not None and (count > 1 or counts[key] > 1)
        )
        log_event(
            "coverage", source=_SOURCE, command=command,
            stage=f"{stage_prefix}effective", status=recovery.get("effectiveStatus", "unavailable"),
            base_results=len(results), devices=correlated, ambiguous=ambiguous,
            unmatched=len(results) - correlated - ambiguous,
            ambiguous_details=sum(count for key, count in counts.items() if key is not None and count > 1),
            unmatched_details=len(details) - sum(counts.values()) + counts.get(None, 0),
            uncorrelated_details=sum(
                count for key, count in counts.items()
                if key is not None and base_counts[key] != 1
            ),
        )


def _write_event(command: str, stage: str, output: object, records: int,
                 disposition: str, **fields: object) -> None:
    log_event("write", source=_SOURCE, command=command, stage=stage,
              output=str(output) if output is not None else "unavailable",
              records=records, disposition=disposition, **fields)


def _dispatch_diagnostics_list(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    raw_arg: object,
    fields: dict[str, str] | None,
    finish: Callable[[Any], Any],
) -> Any:
    diagnostics = client.list_diagnostics(
        fields=fields,
        raw=raw_arg,
        with_meta=args.with_meta,
    )
    if raw_arg is True:
        return finish(diagnostics)

    no_enrich = getattr(args, "no_enrich_mac_counters", False)
    if args.with_meta and isinstance(diagnostics, dict):
        items = diagnostics.get("items")
        if isinstance(items, list):
            if not no_enrich:
                _apply_mac_enrichment(items)
                _apply_time_stats_enrichment(items)
            _apply_border_router_enrichment(items)
            _apply_role_evidence_normalization(items)
        return finish(convert_keys_to_camel_case(diagnostics))

    if isinstance(diagnostics, list):
        if not no_enrich:
            _apply_mac_enrichment(diagnostics)
            _apply_time_stats_enrichment(diagnostics)
        _apply_border_router_enrichment(diagnostics)
        _apply_role_evidence_normalization(diagnostics)
    return finish(convert_keys_to_camel_case(diagnostics))


def _dispatch_diagnostics_get(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    raw_arg: object,
    finish: Callable[[Any], Any],
) -> Any:
    result = client.get_diagnostic(args.diagnostics_id, raw=raw_arg)
    if raw_arg is True or not isinstance(result, dict):
        return finish(result)
    result = normalize_input_record(result, source="rest")
    _apply_border_router_enrichment([result])
    return finish(convert_keys_to_camel_case(result))


def _dispatch_diagnostics_fetch(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    raw_arg: object,
    finish: Callable[[Any], Any],
) -> Any:
    primary_types = resolve_types(args)
    fallback_types = resolve_fallback_types(args)
    result = fetch_device_with_fallback(
        client,
        args.device_id,
        primary_types,
        fallback_types,
        destination_type=args.destination_type,
        task_timeout=args.task_timeout,
        poll_interval=args.poll_interval,
        poll_timeout=args.poll_timeout,
        raw=raw_arg,
    )
    if raw_arg is True:
        return finish(result)
    if not getattr(args, "no_enrich_mac_counters", False):
        _apply_mac_enrichment([result])
    if isinstance(result, dict):
        _apply_border_router_enrichment([result])
        result = normalize_input_record(result, source="rest")
    return finish(convert_keys_to_camel_case(result))


def _run_multicast_hybrid(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    devices: Sequence[Any] | Callable[[], Sequence[Any]],
    *,
    command: str = _DIAGNOSTICS_COMMAND,
    on_coverage: Callable[[MulticastCoverage, str], None] | None = None,
) -> tuple[MulticastCoverage, dict[str, Any]]:
    """Collect ff03 and ff33 replies before unicast; stop if an action may still be active.

    A callable ``devices`` is resolved after A1 so its first checkpoint is not delayed by
    inventory refresh; that time is excluded from ``multicastElapsedS``.
    """
    started = time.monotonic()
    ff03 = TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS
    task_timeout = args.task_timeout
    levels, timing = client.resolve_multicast_options(
        [*MULTICAST_HYBRID_FF03_LEVELS, *MULTICAST_DIAGNOSTIC_TLV_LADDER],
        task_timeout=task_timeout, poll_interval=args.poll_interval,
        poll_timeout=getattr(args, "poll_timeout", None),
        max_results=MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS,
    )
    ff03_levels, ff33_levels = levels[:2], levels[2:]
    inventory_elapsed = 0.0
    expand = bool(getattr(args, "children_expand_by_rloc", True))
    results: list[MulticastLevelResult] = []
    stages: dict[str, Any] = {}

    def step_start(group_kind: str) -> Callable[[str, list[str]], None]:
        def start(name: str, types: list[str]) -> None:
            log_event("step_start", source=_SOURCE, command=command,
                      stage=f"hybrid-{name}", group_kind=group_kind, types=types)
        return start

    def step_end(group_kind: str) -> Callable[[MulticastLevelResult], None]:
        def end(result: MulticastLevelResult) -> None:
            log_event(
                "step_end", source=_SOURCE, command=command, stage=f"hybrid-{result.level}",
                group_kind=group_kind, action_id=result.action_id, outcome=result.outcome,
                reason=result.reason, elapsed_s=result.elapsed_s, valid=len(result.items),
            )
        return end

    def run(group: str, group_kind: str, run_levels: list[tuple[str, list[str]]]) -> list[MulticastLevelResult]:
        ran = client.fetch_multicast_diagnostics_ladder(
            group, levels=run_levels, task_timeout=timing.task_timeout,
            poll_interval=timing.poll_interval, poll_timeout=timing.poll_timeout,
            max_results=MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS,
            on_start=step_start(group_kind), on_end=step_end(group_kind),
        )
        stopping = next((result for result in ran if result.stops_ladder), None)
        if stopping is not None:
            log_event("collector_summary", source=_SOURCE, command=command,
                      stage="hybrid", outcome="stopped", level=stopping.level,
                      reason=stopping.outcome, action_id=stopping.action_id)
            raise OTBRActionError(
                f"Multicast hybrid {stopping.level} stopped ({stopping.outcome}); a diagnostic "
                "action may still be active, so unicast collection was not started",
                stopping.action_id or "", stopping.outcome,
            )
        return ran

    results += run(ff03, "all-ftds-and-meds", ff03_levels[:1])
    a1 = build_multicast_coverage(results)
    if on_coverage is not None:
        on_coverage(a1, "hybrid-A1")
    if callable(devices):
        inventory_started = time.monotonic()
        devices = devices()
        inventory_elapsed = time.monotonic() - inventory_started
    routers = [
        device["id"] for device in devices
        if isinstance(device, dict) and isinstance(device.get("id"), str)
        and str(device.get("role") or "").lower() in ("router", "leader")
    ]
    uncovered = [ext for ext in routers if a1.router_record(ext, require_child_table=expand) is None]
    if uncovered:
        results += run(ff03, "all-ftds-and-meds", ff03_levels[1:])
        if on_coverage is not None:
            on_coverage(build_multicast_coverage(results), "hybrid-A2")
    else:
        stages["A2"] = "skipped-all-routers-covered"

    ff33_results: list[MulticastLevelResult] = []
    ff33_scope_verified = False
    ff33_group: str | None = None
    scope_meta: dict[str, Any] = {}
    try:
        before = client.read_multicast_scope(require_prefix=True)
    except OTBRClientError as exc:
        before = None
        stages["B"] = "skipped-group-unresolved"
        scope_meta["scopeReadError"] = str(exc)
    if before is not None:
        scope_meta.update(before.metadata())
        ff33_group = build_all_thread_nodes_group(before.mesh_local_prefix)
        ff33_results = run(ff33_group, "all-thread-nodes", ff33_levels)
        if any(result.post_attempted for result in ff33_results):
            try:
                after = client.read_multicast_scope(require_prefix=True)
                scope_meta["scopeAfter"] = after.metadata()
                scope_failure = before.compare(after)
            except OTBRClientError as exc:
                scope_failure = "network-scope-unverified"
                scope_meta["scopeAfter"] = {"error": str(exc)}
            if scope_failure is not None:
                stages["B"] = f"discarded-{scope_failure}"
            else:
                ff33_scope_verified = True
        if "B" not in stages:
            results += ff33_results
    ladder = merge_multicast_ladder_results([*results, *(ff33_results if "B" in stages else [])])
    meta = {
        "groups": {"ff03": ff03, "ff33": ff33_group},
        "routerRule": f"more than {MULTICAST_HYBRID_ROUTER_MIN_TLVS} ff03 TLVs",
        "stages": stages, "ladder": ladder["ladder"], "conflicts": ladder["conflicts"],
        "multicastElapsedS": time.monotonic() - started - inventory_elapsed, **scope_meta,
    }
    # No POST means no verified reply; keep the original ladder metadata.
    coverage = build_multicast_coverage(
        results if ff33_scope_verified else [result for result in results if result.level.startswith("A")]
    )
    if ff33_scope_verified and on_coverage is not None:
        on_coverage(coverage, "hybrid-ff33")
    return coverage, meta


def _hybrid_summary(
    outcome: dict[str, Any],
    meta: dict[str, Any],
    *,
    command: str = _DIAGNOSTICS_COMMAND,
) -> dict[str, Any]:
    covered = Counter(
        str(record.get("role")) for record in outcome.get("deviceResults", [])
        if isinstance(record, dict) and record.get("coverageResult") == "multicast-satisfied"
    )
    expansion = outcome.get("childrenExpansion")
    expanded = expansion.get("results") if isinstance(expansion, dict) else None
    summary = {
        **meta,
        "multicastSatisfied": {
            "routers": covered["router"] + covered["leader"],
            "children": covered["child"],
            "expansionTargets": sum(
                isinstance(record, dict) and record.get("coverageResult") == "multicast-satisfied"
                for record in expanded or []
            ),
        },
        "unicastAttempted": outcome.get("attemptedCount"),
    }
    log_event(
        "collector_summary", source=_SOURCE, command=command, stage="hybrid",
        outcome="completed", **{f"satisfied_{key}": value for key, value in summary["multicastSatisfied"].items()},
        unicast_attempted=summary["unicastAttempted"], elapsed_s=meta["multicastElapsedS"],
    )
    return summary


def _default_multicast_hybrid(args: argparse.Namespace, policy: str, raw_arg: object) -> bool:
    """Default-on only where the hybrid is supported and cheaper than unicast."""
    return (
        getattr(args, "destination_type", DestinationType.EXTENDED)
        == DestinationType.EXTENDED
        and policy == "mode-aware"
        and raw_arg is not True
        and not getattr(args, "device_ids", None)
    )


def _load_prior_child_rloc_owners(output_path: str | Path | None) -> dict[int, str] | None:
    """Read child RLOC16 owners from the previous saved fetch-all, if usable."""
    if output_path is None:
        return None
    try:
        with open(output_path, encoding="utf-8") as handle:
            return build_prior_child_rloc_owners(json.load(handle))
    except (OSError, ValueError) as exc:
        logging.debug("No prior fetch-all snapshot for relocated children: %s", exc)
        return None


def _dispatch_diagnostics_fetch_all(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    raw_arg: object,
    finish: Callable[..., Any],
    output_path: str | Path | None,
) -> Any:
    expand_by_rloc = bool(getattr(args, "children_expand_by_rloc", True))
    if expand_by_rloc and args.destination_type != DestinationType.EXTENDED:
        raise OTBRUsageError(
            "Child RLOC expansion requires --destination-type "
            f"{DestinationType.EXTENDED}; use --no-children-expand-by-rloc "
            "with alternate destination types"
        )
    resolved_types = resolve_types(args)
    fallback_types = resolve_fallback_types(args)
    progressive_fallback = use_progressive_fallback(args)
    no_basic_fallback = getattr(args, "no_basic_fallback", False)
    child_options = resolve_child_collection_options(args)
    requested_hybrid = getattr(args, "multicast_hybrid", False)
    if requested_hybrid is None:
        multicast_hybrid = _default_multicast_hybrid(args, child_options["policy"], raw_arg)
        if not multicast_hybrid:
            logging.info("Multicast hybrid disabled for this fetch-all: unsupported options")
    else:
        multicast_hybrid = bool(requested_hybrid)
    if multicast_hybrid:
        if args.destination_type != DestinationType.EXTENDED:
            raise OTBRUsageError(
                f"--multicast-hybrid requires --destination-type {DestinationType.EXTENDED}"
            )
        if child_options["policy"] != "mode-aware" or raw_arg is True:
            raise OTBRUsageError(
                "--multicast-hybrid requires the default/recommended diagnostic policy "
                "and does not support --raw"
            )
    do_enrich = not getattr(args, "no_enrich_mac_counters", False)
    do_update = not getattr(args, "no_update_devices", False)
    logging.info(
        "Diagnostic child policy=%s, MTD fast=%s, MTD detail=%s, child retry=%s",
        child_options["policy"],
        child_options["fast"],
        child_options["detail"],
        child_options["retry_enabled"],
    )

    requested_device_ids = getattr(args, "device_ids", None)

    def load_selected_devices() -> list[Any]:
        if do_update:
            devices = client.fetch_device_collection(
                device_count=getattr(args, "device_count", 255),
                items_only=True,
            )
        else:
            devices = client.list_devices(raw=False)
        if not requested_device_ids:
            return devices
        devices_by_id = {
            device["id"].lower(): device
            for device in devices
            if isinstance(device, dict)
            and isinstance(device.get("id"), str)
        }
        return [
            devices_by_id.get(device_id.lower(), device_id)
            if isinstance(device_id, str)
            else device_id
            for device_id in requested_device_ids
        ]

    selected_devices: list[Any] = []
    if not multicast_hybrid:
        selected_devices = load_selected_devices()

    checkpoint_path = None
    if output_path:
        output_file = Path(output_path)
        checkpoint_path = output_file.parent / create_checkpoint_filename(
            output_file.name
        )

    def prepare_live(results: list[Any]) -> None:
        if raw_arg is not True:
            _apply_role_evidence_normalization(
                results, include_otbr_reed=True
            )
            _apply_border_router_enrichment(results)

    overlay = _DiagnosticCheckpointOverlay(
        prepare_live, checkpoint_path, "otbr-restapi diagnostics fetch-all",
        raw=raw_arg is True, device_ids=requested_device_ids,
    )
    clear_diagnostics = not getattr(args, "preserve_diagnostics", False)
    multicast_coverage = None
    hybrid_meta: dict[str, Any] | None = None
    if multicast_hybrid:
        # Clear once before multicast so later unicast clears cannot drop its results.
        if clear_diagnostics:
            client.delete_all_diagnostics()

        def load_after_a1() -> list[Any]:
            selected_devices[:] = load_selected_devices()
            return selected_devices

        # Inventory refresh runs after A1 so the first checkpoint is not delayed by it.
        multicast_coverage, hybrid_meta = _run_multicast_hybrid(
            client, args, load_after_a1, on_coverage=overlay.seed,
        )

    prior_child_rloc_owners = (
        _load_prior_child_rloc_owners(output_path) if expand_by_rloc else None
    )

    def _on_checkpoint(results, _idx, _total, device_id, _status):
        overlay.write(
            results,
            "expansion"
            if isinstance(device_id, str)
            and device_id.startswith(RLOC_EXPANSION_PROGRESS_PREFIX)
            else "device",
        )

    def _on_pass_checkpoint(
        results, _idx, _total, device_id, pass_name
    ):
        prefix = (
            "expansion-"
            if isinstance(device_id, str)
            and device_id.startswith(RLOC_EXPANSION_PROGRESS_PREFIX)
            else ""
        )
        overlay.write(results, f"{prefix}pass:{pass_name}")

    progress_fn, rejected_progress_fn = make_batch_progress_fns(
        len(selected_devices), not getattr(args, "no_progress", False),
        command=_DIAGNOSTICS_COMMAND, stage="initial", expansion_stage="expansion",
    )
    outcome = client.fetch_all_devices_diagnostics(
        selected_devices,
        types=resolved_types,
        destination_type=args.destination_type,
        task_timeout=args.task_timeout,
        poll_interval=args.poll_interval,
        poll_timeout=args.poll_timeout,
        clear_diagnostics=clear_diagnostics and not multicast_hybrid,
        fallback_types=fallback_types,
        progressive_fallback=progressive_fallback,
        include_basic_fallback=not no_basic_fallback,
        child_collection_policy=child_options["policy"],
        children_fetch_fast=child_options["fast"],
        children_fetch_detail=child_options["detail"],
        child_retry_enabled=child_options["retry_enabled"],
        child_task_timeout=child_options["task_timeout"],
        child_poll_timeout=child_options["poll_timeout"],
        children_expand_by_rloc=expand_by_rloc,
        multicast_coverage=multicast_coverage,
        prior_child_rloc_owners=prior_child_rloc_owners,
        raw=raw_arg,
        on_progress=progress_fn,
        on_rejected_progress=rejected_progress_fn,
        on_checkpoint=_on_checkpoint,
        on_pass_checkpoint=_on_pass_checkpoint,
    )
    if hybrid_meta is not None:
        outcome["clearedDiagnostics"] = clear_diagnostics
        outcome["multicastHybrid"] = _hybrid_summary(outcome, hybrid_meta)
    _log_diagnostic_facts(outcome)
    guard_affected = _has_unresolved_iid_skip(outcome)
    expansion = outcome.get("childrenExpansion")
    expansion_incomplete = isinstance(expansion, dict) and bool(
        expansion.get("partial")
    )
    if output_path is not None:
        outcome_path = _diagnostic_outcome_path(output_path)
        try:
            _write_guard_affected_outcome(
                outcome, outcome_path, raw=raw_arg is True,
                command_name="otbr-restapi diagnostics fetch-all",
            )
        except Exception as exc:
            _write_event(_DIAGNOSTICS_COMMAND, "outcome", outcome_path,
                         len(outcome.get("deviceResults", [])), "failed",
                         error_type=type(exc).__name__)
            raise
        _write_event(_DIAGNOSTICS_COMMAND, "outcome", outcome_path,
                     len(outcome.get("deviceResults", [])), "saved")
    else:
        _write_event(_DIAGNOSTICS_COMMAND, "outcome", None,
                     len(outcome.get("deviceResults", [])), "not_requested")
    diagnostics = outcome["items"]
    if raw_arg is not True:
        if do_enrich:
            _apply_mac_enrichment(diagnostics)
            _apply_time_stats_enrichment(diagnostics)
        _apply_role_evidence_normalization(
            diagnostics, include_otbr_reed=True
        )
        _apply_border_router_enrichment(diagnostics)
    if raw_arg is True:
        if getattr(args, "items_only", False):
            payload = diagnostics
        else:
            payload = outcome
    else:
        if getattr(args, "items_only", False):
            payload = convert_keys_to_camel_case(diagnostics)
        else:
            payload = convert_keys_to_camel_case(outcome)
    preserve_prior_dataset = (guard_affected or expansion_incomplete) and not diagnostics
    if preserve_prior_dataset:
        logging.warning(
            "OTBR REST diagnostics fetch-all produced no diagnostics for an "
            "%s; retaining the prior dataset at %s",
            "unresolved-IID skip" if guard_affected else "incomplete child RLOC expansion",
            output_path if output_path is not None else "(no output path resolved)",
        )
    if preserve_prior_dataset:
        _write_event(_DIAGNOSTICS_COMMAND, "final", output_path, len(diagnostics),
                     "retained_previous" if output_path is not None else "not_requested")
        return finish(payload, write=False)
    try:
        return finish(payload, write=True, records=len(diagnostics))
    except Exception as exc:
        _write_event(_DIAGNOSTICS_COMMAND, "final", output_path, len(diagnostics),
                     "failed", error_type=type(exc).__name__)
        raise


def _classify_multicast_run(
    results: list[MulticastLevelResult], *, trial: bool,
) -> tuple[str, str | None, int]:
    if trial:
        result = results[0]
        return result.outcome, result.reason, result.exit_code
    if all(result.outcome == "completed-empty" for result in results):
        return "completed-empty", None, 0
    if all(result.outcome == "completed" for result in results):
        return "completed", None, 0
    l2 = results[1]
    stopping = next((result for result in results if result.stops_ladder), None)
    reason = (
        f"{stopping.level}: {stopping.outcome}" if stopping else
        ", ".join(f"{r.level}: {r.outcome}" for r in results if r.outcome != "completed")
    )
    if l2.items:
        return "partial", reason, 0
    return "incomplete", reason, stopping.exit_code if stopping else l2.exit_code or 5


def _dispatch_diagnostics_multicast(
    client: OTBRRestApiClient, args: argparse.Namespace, raw: bool, output: str | None,
) -> MulticastCommandResult:
    trial = args.types is not None
    ff33 = args.group == "ff33"
    expected_prefix = None
    if args.expect_mesh_local_prefix is not None:
        if not ff33:
            raise OTBRUsageError("--expect-mesh-local-prefix requires --group ff33")
        expected_prefix = normalize_multicast_mesh_local_prefix(args.expect_mesh_local_prefix)
    levels, timing = client.resolve_multicast_options(
        [("custom", _parse_typed_values(args.types))] if trial else MULTICAST_DIAGNOSTIC_TLV_LADDER,
        task_timeout=args.task_timeout, poll_interval=args.poll_interval,
        poll_timeout=args.poll_timeout, max_results=args.max_results,
    )

    started = time.monotonic()
    requested_at = datetime.now(timezone.utc).isoformat()
    group_kind = "all-thread-nodes" if ff33 else "all-ftds-and-meds"
    group = None if ff33 else TD_THREAD_MULTICAST_ADDRESSES_MESH_LOCAL_ALL_FTDS_AND_MEDS
    before: MulticastScope | None = None
    scope_error: str | None = None
    outcome: str | None = None
    reason: str | None = None
    exit_code = 0
    try:
        before = client.read_multicast_scope(require_prefix=ff33)
    except OTBRClientError as exc:
        scope_error = str(exc)
        if ff33:
            outcome, reason, exit_code = "group-unresolved", scope_error, exit_code_for_rest_exception(exc)
        else:
            logging.warning("ff03 active dataset metadata unavailable: %s", scope_error)
    if before is not None and before.mesh_local_prefix is not None and ff33:
        if expected_prefix is not None and expected_prefix != before.mesh_local_prefix:
            outcome, reason, exit_code = "prefix-mismatch", "Active mesh-local prefix differs from assertion", 2
        else:
            group = build_all_thread_nodes_group(before.mesh_local_prefix)

    def step_start(name: str, types: list[str]) -> None:
        log_event("step_start", source=_SOURCE, command=_MULTICAST_COMMAND,
                  stage=f"multicast-{name}", group_kind=group_kind, types=types)

    def step_end(result: MulticastLevelResult) -> None:
        if result.outcome == "not-run":
            log_event("step_start", source=_SOURCE, command=_MULTICAST_COMMAND,
                      stage=f"multicast-{result.level}", group_kind=group_kind, state="skipped")
        log_event(
            "step_end", source=_SOURCE, command=_MULTICAST_COMMAND, stage=f"multicast-{result.level}",
            group_kind=group_kind, action_id=result.action_id, outcome=result.outcome, reason=result.reason,
            elapsed_s=result.elapsed_s, references=len(result.result_ids), valid=len(result.items),
            invalid=len(result.invalid), unretrieved=len(result.unretrieved),
            eui_count=sum("eui" in item for item in result.items),
        )

    scope_after: dict[str, Any] | None = None
    if outcome is None and group is not None:
        results = client.fetch_multicast_diagnostics_ladder(
            group, levels=levels, task_timeout=timing.task_timeout, poll_interval=timing.poll_interval,
            poll_timeout=timing.poll_timeout, max_results=args.max_results, on_start=step_start, on_end=step_end,
        )
        outcome, reason, exit_code = _classify_multicast_run(results, trial=trial)
        if ff33 and before is not None and any(result.post_attempted for result in results):
            try:
                after = client.read_multicast_scope(require_prefix=True)
                scope_after = after.metadata()
                scope_failure = before.compare(after)
            except OTBRClientError as exc:
                scope_failure = "network-scope-unverified"
                scope_after = {"error": str(exc)}
            if scope_failure is not None:
                outcome, reason, exit_code = scope_failure, "Post-run active dataset scope check failed", 5
    else:
        results = [MulticastLevelResult(name, types, reason=outcome) for name, types in levels]
        for result in results:
            step_end(result)

    merged = merge_multicast_ladder_results(results)
    items = merged.pop("items")
    _apply_mac_enrichment(items)
    _apply_time_stats_enrichment(items)
    meta = {
        "group": group, "groupKind": group_kind, "mode": "single" if trial else "ladder",
        "taskTimeout": timing.task_timeout, "requestedAt": requested_at,
        "completedAt": datetime.now(timezone.utc).isoformat(), "elapsedS": time.monotonic() - started,
        "coverage": "observed-responders-only", "partial": outcome == "partial",
        **merged, **(before.metadata() if before is not None else {}),
    }
    if expected_prefix is not None:
        meta["expectedMeshLocalPrefix"] = expected_prefix
    if scope_after is not None:
        meta["scopeAfter"] = scope_after
    if scope_error is not None:
        meta["scopeReadError"] = scope_error
    if trial:
        meta["types"] = levels[0][1]

    snapshot = convert_keys_to_camel_case({"items": items, "meta": {"multicast": meta}})
    outcome_path = None
    if trial:
        disposition = "skipped-non-default-types"
    elif output is None:
        disposition = "not-requested"
    elif outcome in ("completed", "partial"):
        try:
            save_json_atomic(snapshot, output)
            disposition = "saved"
        except (OSError, ValueError, TypeError) as exc:
            logging.error("Failed to publish multicast snapshot at %s: %s", output, exc)
            disposition, exit_code = "write-failed", 1
    else:
        disposition = "retained-previous" if Path(output).exists() else "not-created"

    evidence = {
        "outcome": outcome, "reason": reason, "exitCode": exit_code, "snapshotWrite": disposition,
        **meta,
    }
    payload = {**snapshot, "outcome": evidence}
    log_event(
        "collector_summary", source=_SOURCE, command=_MULTICAST_COMMAND, stage="multicast",
        group_kind=group_kind, outcome=outcome, reason=reason, snapshot_write=disposition,
        action_ids=[r.action_id for r in results if r.action_id], merged_count=meta["mergedCount"],
        eui_count=meta["mergedEuiCount"], elapsed_s=meta["elapsedS"], exit_code=exit_code,
    )
    if output is not None:
        snapshot_name, outcome_name = MULTICAST_OUTPUT_FILES[args.group]
        snapshot_path = Path(output)
        outcome_path = (
            snapshot_path.with_name(outcome_name)
            if snapshot_path.name == snapshot_name else _diagnostic_outcome_path(snapshot_path)
        )
        save_json_atomic({**evidence, "items": snapshot["items"]}, outcome_path)
    elif raw:
        payload["raw"] = [
            {"level": result.level, "action": result.action, "diagnostics": result.diagnostic_documents}
            for result in results
        ]
    summary = f"Multicast {args.group}: {outcome}; snapshot {disposition}; exit {exit_code}"
    if outcome_path is not None:
        summary += f"; outcome written to {outcome_path}"
    return MulticastCommandResult(payload, exit_code, summary)


def dispatch_diagnostics(
    client: OTBRRestApiClient,
    args: argparse.Namespace,
    raw_arg: object,
    fields: dict[str, str] | None,
) -> Any:
    output_path = getattr(args, "resolved_output_path", None)
    if args.diagnostics_command == "multicast":
        return _dispatch_diagnostics_multicast(client, args, raw_arg is True, output_path)
    single = args.diagnostics_command != "fetch-all"
    started = time.monotonic() if single else 0.0
    operation_returned = False

    def finish(result: Any, *, write: bool = True, records: int | None = None) -> Any:
        nonlocal operation_returned
        if not write:
            return result
        if records is not None:
            if output_path is None:
                _write_event(_DIAGNOSTICS_COMMAND, "final", None, records, "not_requested")
                if raw_arg is True:
                    return emit_rest_command_output(
                        result, output_path, logger=logging.getLogger(__name__), raw=True
                    )
                return emit_rest_command_output(result, output_path, logger=logging.getLogger(__name__))
            return emit_rest_command_output(
                result, output_path, logger=logging.getLogger(__name__),
                raw=raw_arg is True,
                on_write=lambda written: _write_event(
                    _DIAGNOSTICS_COMMAND, "final", output_path, records,
                    "saved" if written else "retained_previous",
                ),
            )
        operation_returned = True
        command = f"diagnostics {args.diagnostics_command}"
        log_event(
            "operation_end", source=_SOURCE, command=command, stage="operation",
            state="returned", elapsed_s=time.monotonic() - started,
        )
        return emit_rest_observed_output(
            result, output_path, command=command, stage="final",
            single=args.diagnostics_command != "list",
            raw=raw_arg is True, logger=logging.getLogger(__name__),
            emitter=emit_rest_command_output,
        )

    try:
        if args.diagnostics_command == "list":
            return _dispatch_diagnostics_list(client, args, raw_arg, fields, finish)
        if args.diagnostics_command == "get":
            return _dispatch_diagnostics_get(client, args, raw_arg, finish)
        if args.diagnostics_command == "fetch":
            return _dispatch_diagnostics_fetch(client, args, raw_arg, finish)
        if args.diagnostics_command == "fetch-all":
            return _dispatch_diagnostics_fetch_all(
                client, args, raw_arg, finish, output_path
            )
        raise ValueError("Unsupported diagnostics command")
    finally:
        if single and not operation_returned:
            log_event(
                "operation_end", source=_SOURCE,
                command=f"diagnostics {args.diagnostics_command}", stage="operation",
                state="raised", elapsed_s=time.monotonic() - started,
            )
