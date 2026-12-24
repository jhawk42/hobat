"""Turn cached collections into one stored health check. Never collects."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from td_source_authority import source_rank
from td_const import (
    EXTADDR_DEVICE_LABEL_MAP_FILENAME,
    HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME,
)
from td_device_fields import get_canonical_ext_address, normalize_input_record
from td_health_checks import (
    CHECK_DATASET_ID, COUNTER_FILES, CheckFacts, build_check_facts, raw_mac_counters,
)
from td_health_manifest import HealthDataset, load_health_manifest
from td_health_observation_model import (
    Completeness,
    DeviceSample,
    MetricSample,
    Observation,
    RelationshipSample,
    SourceEvidence,
    device_id_from_ext_address,
    relationship_id,
)
from otbr_cli_util import canonical_router_rloc16, classify_meshdiag_router_table
from td_health_roster import RosterFact, extract_roster_facts
from td_health_sqlite import SQLiteHealthStore
from td_network_identity import network_id_from_ext_pan_id
from td_health_unified import SAMPLE_CONTRACT, digest, plain, timestamp


class HealthProcessingError(RuntimeError):
    """Raised when cached inputs cannot be processed safely."""


@dataclass(frozen=True)
class HealthCheck:
    observation: Observation
    facts: CheckFacts
    roster_facts: tuple[RosterFact, ...] = ()


@dataclass(frozen=True)
class _SampleRegistration:
    normalized_by_file: dict[str, list[dict[str, Any]]]
    devices: dict[str, dict[str, Any]]
    rloc_devices: dict[str, str | None]


@dataclass(frozen=True)
class _SampleProjection:
    devices: dict[str, dict[str, Any]]
    relationships: dict[str, RelationshipSample]
    metrics: dict[tuple[str, str, str], MetricSample]


@dataclass(frozen=True)
class _ProcessingInputSnapshot:
    payloads: dict[str, Any]
    sources: list[SourceEvidence]
    mtimes: list[int]
    completeness: Completeness
    unified_context: Mapping[str, Any]
    evidence_files: frozenset[str]
    tables_not_provided: frozenset[tuple[str, str]] = frozenset()
    rest_diagnostics: Mapping[str, Any] | None = None
    rest_child_identities: Mapping[tuple[str, int], str] | None = None
    unresolved_rest_children: bool = False
    source_states: Mapping[str, str] | None = None


def _stable_read(path: Path) -> tuple[Any, str, int]:
    try:
        before = path.stat()
        content = path.read_bytes()
        after = path.stat()
    except OSError as exc:
        raise HealthProcessingError(f"Cannot read {path.name}: {exc}") from exc
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise HealthProcessingError(f"Input changed while reading: {path.name}")
    try:
        payload = json.loads(content)
    except json.JSONDecodeError as exc:
        raise HealthProcessingError(f"Invalid JSON in {path.name}: {exc}") from exc
    return payload, hashlib.sha256(content).hexdigest(), after.st_mtime_ns


def _records(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [item for item in payload if isinstance(item, dict)]
    if isinstance(payload, dict):
        items = payload.get("items")
        if isinstance(items, list):
            return [item for item in items if isinstance(item, dict)]
        return [payload]
    return []


def _outcome_state(payload: Any) -> Completeness:
    if not isinstance(payload, dict):
        return Completeness.PARTIAL
    if payload.get("partial") is True:
        return Completeness.PARTIAL
    results = payload.get("deviceResults")
    if isinstance(results, list):
        statuses = [item.get("status") for item in results if isinstance(item, dict)]
        if not statuses or any(status != "completed" for status in statuses):
            return Completeness.PARTIAL
        if isinstance(payload.get("completedAt"), str):
            return Completeness.COMPLETE
    return Completeness.DEGRADED


def _percent_fraction(value: Any, filename: str) -> float | None:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return None
    number = float(value)
    # OTBR CLI and Matter report percentages; OTBR REST already reports fractions.
    if filename.startswith(("td-otbr-cli-meshdiag-", "td-ha-matter-ws-")):
        return number / 100.0
    return number


def _number(value: Any) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    return None


def _integer(value: Any) -> int | None:
    number = _number(value)
    return int(number) if number is not None else None


def _rloc_lookup_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.lower()
    digits = value[2:]
    if (
        value.startswith("0x") and 1 <= len(digits) <= 4
        and all(character in "0123456789abcdef" for character in digits)
    ):
        return f"0x{int(digits, 16):04x}"
    return value


def _normalize_samples(
    dataset: HealthDataset, payloads: Mapping[str, Any],
    tables_not_provided: frozenset[tuple[str, str]] = frozenset(),
    rest_child_identities: Mapping[tuple[str, int], str] | None = None,
) -> tuple[
    tuple[DeviceSample, ...],
    tuple[RelationshipSample, ...],
    tuple[MetricSample, ...],
]:
    ordered_files = sorted(
        dataset.files, key=lambda filename: (-source_rank(filename), filename)
    )
    registration = _register_sample_devices(dataset, payloads, ordered_files)
    projection = _project_sample_evidence(
        dataset, registration, tables_not_provided, rest_child_identities,
    )
    device_samples = tuple(
        DeviceSample(
            device_id=device_id,
            ext_address=value["extAddress"],
            role=value["role"],
            state=value["state"],
            is_border_router=value["isBorderRouter"],
            source_files=tuple(sorted(value["sourceFiles"])),
        )
        for device_id, value in sorted(projection.devices.items())
    )
    return (
        device_samples,
        tuple(projection.relationships[key] for key in sorted(projection.relationships)),
        tuple(projection.metrics[key] for key in sorted(projection.metrics)),
    )


def _register_sample_devices(
    dataset: HealthDataset,
    payloads: Mapping[str, Any],
    ordered_files: list[str],
) -> _SampleRegistration:
    devices: dict[str, dict[str, Any]] = {}
    rloc_devices: dict[str, str | None] = {}
    normalized_by_file: dict[str, list[dict[str, Any]]] = {}
    for filename in ordered_files:
        normalized_by_file[filename] = [
            normalize_input_record(record, source=filename)
            for record in _records(payloads[filename])
        ]
        for record in normalized_by_file[filename]:
            ext_address = get_canonical_ext_address(record)
            try:
                device_id = device_id_from_ext_address(ext_address)
            except ValueError:
                continue
            current = devices.setdefault(
                device_id,
                {
                    "extAddress": ext_address,
                    "role": None,
                    "state": None,
                    "isBorderRouter": False,
                    "sourceFiles": set(),
                },
            )
            current["sourceFiles"].add(filename)
            for field in ("role", "state"):
                if current[field] is None and isinstance(record.get(field), str):
                    current[field] = record[field]
            current["isBorderRouter"] = current["isBorderRouter"] or record.get("isBorderRouter") is True
            rloc = record.get("rloc16")
            key = _rloc_lookup_key(rloc)
            if key is not None:
                if key in rloc_devices and rloc_devices[key] != device_id:
                    rloc_devices[key] = None
                else:
                    rloc_devices[key] = device_id
    # Label maps enrich names only; they are not presence evidence.
    devices = {
        device_id: value for device_id, value in devices.items()
        if value["sourceFiles"] - {EXTADDR_DEVICE_LABEL_MAP_FILENAME}
    }
    return _SampleRegistration(
        normalized_by_file,
        devices,
        rloc_devices,
    )


def _project_sample_evidence(
    dataset: HealthDataset,
    registration: _SampleRegistration,
    tables_not_provided: frozenset[tuple[str, str]] = frozenset(),
    rest_child_identities: Mapping[tuple[str, int], str] | None = None,
) -> _SampleProjection:
    devices = registration.devices
    rloc_devices = registration.rloc_devices
    relationships: dict[str, RelationshipSample] = {}
    metrics: dict[tuple[str, str, str], MetricSample] = {}
    for filename, records in registration.normalized_by_file.items():
        for record in records:
            reporter_id: str | None = None
            try:
                reporter_id = device_id_from_ext_address(get_canonical_ext_address(record))
            except ValueError:
                rloc = _rloc_lookup_key(record.get("rloc16"))
                if rloc is not None:
                    reporter_id = rloc_devices.get(rloc)
            if reporter_id is None:
                continue
            mac_counters = record.get("macCounters")
            if isinstance(mac_counters, dict):
                denominator = _number(mac_counters.get("ifTotalPkts"))
                for field, metric_name in (
                    ("ifTotalErrorsTotalPktsRatio", "totalMacErrorRatio"),
                    ("ifTotalDiscardsTotalPktsRatio", "totalMacDiscardRatio"),
                ):
                    value = _number(mac_counters.get(field))
                    if value is not None and denominator is not None and denominator > 0:
                        metrics[(reporter_id, metric_name, filename)] = MetricSample(
                            reporter_id, metric_name, value, "ratio", denominator, filename
                        )
                if filename in COUNTER_FILES:
                    for metric_name, value in raw_mac_counters(mac_counters, filename).items():
                        metrics[(reporter_id, metric_name, filename)] = MetricSample(
                            reporter_id, metric_name, value, "count", None, filename
                        )
            mle_counters = record.get("mleCounters")
            if isinstance(mle_counters, dict):
                for field, metric_name in (
                    ("newParentCount", "parentChanges"),
                    ("partIdChangesCount", "partitionIdChanges"),
                    ("betterPartIdAttachAttemptsCount", "betterPartitionAttachAttempts"),
                    ("totalParentPartitionChangesCount", "totalParentPartitionChanges"),
                ):
                    value = _number(mle_counters.get(field))
                    if value is not None:
                        metrics[(reporter_id, metric_name, filename)] = MetricSample(
                            reporter_id, metric_name, value, "count", None, filename
                        )
            time_statistics = record.get("timeStatistics")
            if isinstance(time_statistics, dict):
                detached_disabled = _number(time_statistics.get("detachedDisabledPct"))
                if detached_disabled is None:
                    detached = _number(time_statistics.get("detachedPct"))
                    disabled = _number(time_statistics.get("disabledPct"))
                    if detached is not None or disabled is not None:
                        detached_disabled = (detached or 0.0) + (disabled or 0.0)
                for value, metric_name in (
                    (_number(time_statistics.get("routerPct")), "routerRolePercent"),
                    (detached_disabled, "detachedDisabledPercent"),
                ):
                    if value is not None:
                        metrics[(reporter_id, metric_name, filename)] = MetricSample(
                            reporter_id, metric_name, value, "percent", None, filename
                        )
            error = record.get("error")
            # Only routers the Unified builder accepted as not-provided are exempt.
            if ((filename, canonical_router_rloc16(record.get("rloc16"))) in tables_not_provided
                    and classify_meshdiag_router_table(record) == "not-provided"):
                metrics[(reporter_id, "meshdiagTableNotProvided", filename)] = MetricSample(
                    reporter_id, "meshdiagTableNotProvided", 1.0, "flag", None, filename
                )
            elif isinstance(error, dict) and error.get("type") == "ResponseTimeout":
                metrics[(reporter_id, "diagnosticTimeout", filename)] = MetricSample(
                    reporter_id, "diagnosticTimeout", 1.0, "flag", None, filename
                )
            for field, metric_name in (
                ("totalLink1", "observedLinkQuality1Count"),
                ("totalLink2", "observedLinkQuality2Count"),
                ("totalLink3", "observedLinkQuality3Count"),
            ):
                value = _number(record.get(field))
                if value is not None:
                    metrics[(reporter_id, metric_name, filename)] = MetricSample(
                        reporter_id, metric_name, value, "count", None, filename
                    )
            for child_field in ("routerNeighbors", "children", "childTable"):
                children = record.get(child_field)
                if not isinstance(children, list):
                    continue
                for raw_child in children:
                    if not isinstance(raw_child, dict):
                        continue
                    child = normalize_input_record(raw_child, source=filename)
                    if (
                        filename == OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME
                        and child_field == "childTable" and rest_child_identities is not None
                    ):
                        child_number = child.get("childId")
                        resolved = (
                            rest_child_identities.get((reporter_id.removeprefix("extaddr:"), child_number))
                            if type(child_number) is int else None
                        )
                        child_id = f"extaddr:{resolved}" if resolved is not None else None
                    else:
                        try:
                            child_id = device_id_from_ext_address(get_canonical_ext_address(child))
                        except ValueError:
                            child_rloc = _rloc_lookup_key(child.get("rloc16"))
                            child_id = rloc_devices.get(child_rloc) if child_rloc is not None else None
                    if child_id is None or child_id == reporter_id:
                        continue
                    if child_id not in devices:
                        devices[child_id] = {
                            "extAddress": child_id.removeprefix("extaddr:"),
                            "role": "child" if child_field != "routerNeighbors" else "router",
                            "state": None,
                            "isBorderRouter": False,
                            "sourceFiles": {filename},
                        }
                    link_id = relationship_id(reporter_id, child_id)
                    relationships[link_id] = RelationshipSample(
                        relationship_id=link_id,
                        relationship_type=(
                            "router-neighbor" if child_field == "routerNeighbors" else "parent-child"
                        ),
                        from_device_id=reporter_id,
                        to_device_id=child_id,
                        link_quality_in=_integer(
                            child.get("linkQuality")
                            if child.get("linkQualityIn") is None else child["linkQualityIn"]
                        ),
                        link_quality_out=_integer(child.get("linkQualityOut")),
                        average_rssi=_number(child.get("averageRssi")),
                        last_rssi=_number(child.get("lastRssi")),
                        link_margin=_number(child.get("linkMargin")),
                        frame_error_rate=_percent_fraction(child.get("frameErrorRate"), filename),
                        message_error_rate=_percent_fraction(child.get("messageErrorRate"), filename),
                        reporter_device_id=reporter_id,
                        source_files=(filename,),
                        queued_message_count=_number(
                            child.get("q_msg")
                            if child.get("queuedMessageCount") is None else child["queuedMessageCount"]
                        ),
                    )
    native_ids: dict[str, set[str]] = {}
    for records in registration.normalized_by_file.values():
        for record in records:
            try:
                device_id = device_id_from_ext_address(get_canonical_ext_address(record))
            except ValueError:
                continue
            for native_id in record.get("nativeNodeIds", []):
                native_ids.setdefault(native_id, set()).add(device_id)
    for filename, records in registration.normalized_by_file.items():
        if not filename.startswith("td-ha-matter-ws-"):
            continue
        for record in records:
            for link in record.get("nativeRelationships", []):
                if link.get("networkType") != "thread" or link.get("unresolvedEndpoints"):
                    continue
                source = native_ids.get(link.get("nativeSourceId"), set())
                target = native_ids.get(link.get("nativeTargetId"), set())
                if len(source) != 1 or len(target) != 1 or source == target:
                    continue
                source_id, target_id = next(iter(source)), next(iter(target))
                forward, backward = link.get("sourceToTarget", {}), link.get("targetToSource", {})
                for reporter, peer, outgoing, incoming in (
                    (source_id, target_id, forward, backward),
                    (target_id, source_id, backward, forward),
                ):
                    lqi_out, lqi_in = _integer(outgoing.get("lqi")), _integer(incoming.get("lqi"))
                    rssi = _number(incoming.get("rssi"))
                    if lqi_out is None and lqi_in is None and rssi is None:
                        continue
                    link_id = relationship_id(reporter, peer)
                    relationships.setdefault(link_id, RelationshipSample(
                        link_id, "router-neighbor", reporter, peer,
                        lqi_in, lqi_out, None, rssi, None, None, None, reporter, (filename,),
                    ))
    return _SampleProjection(
        devices,
        relationships,
        metrics,
    )


def _rest_child_identity_evidence(
    effective: Mapping[str, Any] | None, diagnostics: Any,
) -> tuple[dict[tuple[str, int], str], bool]:
    from td_restapi_diagnostic_recovery import (
        diagnostic_items, qualified_router_tables, unresolved_child_table_identities,
    )

    items = diagnostic_items(diagnostics)
    unresolved = unresolved_child_table_identities(effective, items)
    if effective is None:
        return {}, unresolved
    identities = {
        (table["extAddress"], child["childId"]): child["extAddress"]
        for table in qualified_router_tables(effective, items)
        for child in table["resolvedChildren"]
    }
    return identities, unresolved


def _read_unified_inputs(data_dir, dataset, allow_partial, read_time):
    from td_dataset_catalog import load_dataset_catalog, resolve_dataset
    from td_unified_dataset import (
        UnifiedDatasetError,
        derive_cli_router_table_evidence,
        derive_rest_child_table_coverage,
        read_generation,
        read_original_evidence,
        read_rest_diagnostic_recovery,
        read_rest_mesh_qualification,
    )
    catalog = load_dataset_catalog()
    entry = resolve_dataset(catalog, dataset.dataset_id, source=dataset.datasource_id)
    try:
        view = read_original_evidence(data_dir, entry, catalog=catalog)
    except (UnifiedDatasetError, ValueError, OSError) as exc:
        raise HealthProcessingError(f"Unified evidence is unavailable: {exc}") from exc
    report, metadata = view["report"], view["metadata"]
    recipe = dataset.unified_recipe
    if (report["recipeDigest"] != recipe["recipeDigest"]
            or report["authorityDigest"] != recipe["authorityDigest"]
            or plain(recipe["rawInputs"]) != list(view["declarations"].values())):
        raise HealthProcessingError("Unified health recipe/authority closure changed; rebuild explicitly")
    sources = []
    for item in metadata:
        declaration = view["declarations"][item["filename"]]
        if declaration["source"] == "mdns":
            continue
        role = item["role"]
        sources.append(SourceEvidence(
            item["filename"], item.get("sha256") or "",
            "final" if role in {"records", "projection"} else role,
            "valid" if item["status"] == "selected" else item["status"],
            item.get("sourceObservedAt"),
        ))
    sources.sort(key=lambda source: source.filename)
    source_time_provenance = []
    is_v12 = report.get("builderContract") in {
        "unified-assembly-v12", "unified-assembly-v13", "unified-assembly-v14",
    }
    if report.get("builderContract") in {
        "unified-assembly-v11", "unified-assembly-v12", "unified-assembly-v13", "unified-assembly-v14",
    }:
        for item in metadata:
            declaration = view["declarations"][item["filename"]]
            if declaration["source"] == "mdns":
                continue
            role = item["role"]
            source_time_provenance.append({
                "filename": item["filename"],
                "digest": item.get("sha256") or "",
                "kind": "final" if role in {"records", "projection"} else role,
                "state": "valid" if item["status"] == "selected" else item["status"],
                "sourceObservedAt": item.get("sourceObservedAt"),
                "timeProvenance": item.get("timeProvenance"),
                "sourceObservationKind": item.get("sourceObservationKind"),
            })
        source_time_provenance.sort(key=lambda item: item["filename"])
    state = report["healthState"]
    if state not in {"complete", "partial", "degraded"}:
        raise HealthProcessingError("Unified health requires one unambiguous observed network")
    completeness = Completeness(state)
    provisional = {
        filename for filename in view["rows"]
        if (data_dir / filename.replace(".json", ".partial.json")).exists()
        and (data_dir / filename.replace(".json", ".partial.json")).stat().st_mtime_ns
        > (data_dir / filename).stat().st_mtime_ns
    }
    if provisional:
        completeness = Completeness.PARTIAL
        sources = [replace(source, state="provisional") if source.filename in provisional else source
                   for source in sources]
    source_state_by_filename = {source.filename: source.state for source in sources}
    for item in source_time_provenance:
        item["state"] = source_state_by_filename[item["filename"]]
    if completeness is Completeness.PARTIAL and not allow_partial:
        raise HealthProcessingError("Unified evidence is partial; use --allow-partial")
    payloads = dict(view["rows"])
    evidence_files = frozenset(payloads)
    rest_diagnostics = None
    rest_effective_outcome = None
    by_metadata = {item["filename"]: item for item in metadata}
    rest_outcome_metadata = by_metadata.get(OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME)
    rest_diagnostic_metadata = by_metadata.get(OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME)
    if (
        rest_outcome_metadata and rest_diagnostic_metadata
        and rest_outcome_metadata["status"] == rest_diagnostic_metadata["status"] == "selected"
    ):
        try:
            rest_effective_outcome, _ = read_rest_diagnostic_recovery(
                data_dir,
                expected_network=report["networkInstance"],
                expected_outcome_digest=rest_outcome_metadata["sha256"],
                expected_diagnostics_digest=rest_diagnostic_metadata["sha256"],
            )
        except UnifiedDatasetError as exc:
            raise HealthProcessingError(str(exc)) from exc
        if rest_effective_outcome is not None:
            rest_diagnostics = rest_effective_outcome.get("diagnosticRecovery")
            provenance = rest_diagnostics.get("provenance", {}) if rest_diagnostics else {}
            if (
                provenance.get("outcomeScopeSha256") != rest_outcome_metadata.get("scopeSha256")
                or provenance.get("diagnosticsScopeSha256") != rest_diagnostic_metadata.get("scopeSha256")
                or (
                    (report.get("builderContract") in {
                        "unified-assembly-v10", "unified-assembly-v11", "unified-assembly-v12",
                        "unified-assembly-v13", "unified-assembly-v14",
                    }
                     or "restDiagnostics" in report["coverage"])
                    and report["coverage"].get("restDiagnostics") != rest_diagnostics
                )
            ):
                raise HealthProcessingError("Unified REST recovery evidence changed")
    rest_mesh = None
    if is_v12 and dataset.datasource_id in {"otbr-restapi", "multi-source"}:
        from td_const import OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME, OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME
        mesh_outcome = by_metadata.get(OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_OUTCOME_FILENAME, {})
        mesh_final = by_metadata.get(OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME, {})
        if mesh_outcome.get("status") == mesh_final.get("status") == "selected":
            try:
                rest_mesh, _ = read_rest_mesh_qualification(
                    data_dir, expected_network=report["networkInstance"],
                    expected_outcome_digest=mesh_outcome["sha256"], expected_final_digest=mesh_final["sha256"],
                )
            except UnifiedDatasetError as exc:
                raise HealthProcessingError(str(exc)) from exc
        if report["coverage"].get("restMeshDiagnostics") != rest_mesh:
            raise HealthProcessingError("Unified REST mesh qualification changed")
    rest_child_tables = None
    source_states: dict[str, str] = {}
    if dataset.datasource_id == "multi-source" and report.get("builderContract") in {
        "unified-assembly-v10", "unified-assembly-v11", "unified-assembly-v12",
        "unified-assembly-v13", "unified-assembly-v14",
    }:
        coverage = report["coverage"]
        advertised_sources = coverage.get("sources")
        report_reasons = coverage.get("healthReasons")
        if (
            not isinstance(advertised_sources, dict) or not isinstance(report_reasons, list)
            or any(not isinstance(reason, str) for reason in report_reasons)
            or state == "complete" and report_reasons
        ):
            raise HealthProcessingError("Invalid Unified composition coverage")
        reasons = set(report_reasons)
        cli_coverage = {}
        dependency_coverage = {}
        for domain, dependency_id in (
            ("otbr-cli", "otbr_cli_unified"),
            ("otbr-restapi", "otbr_restapi_unified"),
            ("ha-matter-ws", "ha_matter_ws_unified"),
            ("mdns", "mdns_unified"),
        ):
            dependency = resolve_dataset(catalog, dependency_id, source=domain)
            dependency_input = next(
                (item for item in report["inputs"] if item["filename"] == dependency["files"][0]),
                None,
            )
            if dependency_input is None:
                raise HealthProcessingError("Unified dependency coverage is missing")
            if dependency_input["status"] != "selected":
                source_states[domain] = "missing"
                continue
            try:
                primary = read_generation(data_dir, dependency, verify_inputs=True, catalog=catalog)
            except UnifiedDatasetError as exc:
                raise HealthProcessingError(str(exc)) from exc
            source_coverage = advertised_sources.get(domain)
            if not isinstance(source_coverage, dict) or source_coverage.get("coverage") != primary["coverage"]:
                raise HealthProcessingError(f"Unified {domain} dependency coverage changed")
            dependency_coverage[domain] = primary["coverage"]
            source_states[domain] = (
                "partial" if any(view["declarations"][name]["source"] == domain for name in provisional)
                else "missing" if primary["healthState"] == "unavailable" else primary["healthState"]
            )
        cli_coverage = dependency_coverage.get("otbr-cli", {})
        if cli_coverage:
            table_reasons, cli_tables = derive_cli_router_table_evidence(
                view["declarations"], view["allPayloads"],
            )
            reason_prefixes = (
                "incomplete-table-evidence:", "no-answered-router-table:", "uncovered-children:",
            )
            if (
                set(table_reasons) != {
                    reason for reason in cli_coverage.get("healthReasons", ())
                    if reason.startswith(reason_prefixes)
                }
                or cli_tables != cli_coverage.get("tablesNotProvided", [])
            ):
                raise HealthProcessingError("Unified CLI table coverage changed")
        rest_child_tables = derive_rest_child_table_coverage(
            network=report["networkInstance"], metadata=metadata,
            scopes=view["scopes"], payloads=view["payloads"], rows=view["rows"],
            cli_coverage=cli_coverage, rest_effective=rest_effective_outcome,
        )
        if report["coverage"].get("restChildTableCoverage") != rest_child_tables:
            raise HealthProcessingError("Unified REST child-table coverage changed")
        covered = {
            router["rloc16"] for router in (rest_child_tables or {}).get("routers", ())
        }
        expected_tables = {
            (item["file"], item["rloc16"])
            for item in cli_coverage.get("tablesNotProvided", ())
        }
        if rest_child_tables:
            expected_tables.update(
                (filename, router["rloc16"])
                for router in rest_child_tables["routers"] for filename in router["cliFiles"]
            )
        reported_tables = {
            (item["file"], item["rloc16"])
            for item in report["coverage"].get("tablesNotProvided", ())
        }
        if expected_tables != reported_tables:
            raise HealthProcessingError("Unified CLI table exemptions changed")
        for domain, primary_coverage in dependency_coverage.items():
            if domain == "mdns":
                continue
            for reason in primary_coverage.get("healthReasons", ()):
                covered_reason = (
                    domain == "otbr-cli" and reason.startswith("uncovered-children:")
                    and reason.removeprefix("uncovered-children:") in covered
                )
                if (f"{domain}:{reason}" in reasons) == covered_reason:
                    raise HealthProcessingError("Unified dependency coverage reasons changed")
    rest_child_identities, unresolved_rest_children = (
        _rest_child_identity_evidence(
            rest_effective_outcome, view["payloads"].get(OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME),
        ) if rest_diagnostic_metadata else (None, False)
    )
    if unresolved_rest_children and source_states.get("otbr-restapi") == "complete":
        source_states["otbr-restapi"] = "degraded"
    identity_file = dataset.health_profile.identity_file
    if identity_file in view["payloads"]:
        identity = view["payloads"][identity_file]
    else:
        # This companion was verified as part of the committed generation.
        identity, _, _ = _stable_read(data_dir / identity_file)
    try:
        identity_network = network_id_from_ext_pan_id(identity.get("extPanId")) if isinstance(identity, dict) else None
    except ValueError as exc:
        raise HealthProcessingError("Invalid Unified observed network identity") from exc
    if identity_network != report["networkInstance"]:
        raise HealthProcessingError("Unified identity context contradicts the selected observed network")
    payloads[identity_file] = identity
    outcome_file = dataset.health_profile.required_outcomes[0]
    outcome, _, _ = _stable_read(data_dir / outcome_file)
    if (not isinstance(outcome, dict) or outcome.get("contractVersion") != "unified-v1"
            or outcome.get("generationId") != report["generationId"]
            or outcome.get("snapshotSha256") != report["snapshotSha256"]
            or outcome.get("status") != state
            or outcome.get("sourceSetDigest") != report["sourceSetDigest"]):
        raise HealthProcessingError("Invalid Unified health outcome contract")
    # Generated companions never become freshness or observation-identity inputs.
    times = [int(timestamp(s.source_observed_at).timestamp() * 1_000_000_000)
             for s in sources if s.filename in evidence_files and s.source_observed_at]
    if not times:
        raise HealthProcessingError("Original health source time is unavailable")
    if any(timestamp(s.source_observed_at) > read_time.astimezone(timezone.utc)
           for s in sources if s.source_observed_at):
        raise HealthProcessingError("Original Unified evidence time is in the future")
    context = {
        "recipeContractDigest": digest(recipe),
        "reportContractDigest": digest([
            report["contractVersion"], report.get("builderContract"),
            recipe["recipeDigest"], recipe["authorityDigest"],
        ]),
    }
    if source_time_provenance:
        context["sourceTimeProvenance"] = source_time_provenance
        context["sourceTimeProvenanceDigest"] = digest(source_time_provenance)
    if rest_child_tables:
        context["restChildTableCoverage"] = rest_child_tables
    # Revalidate after companion reads and normalization to close read races.
    try:
        if read_generation(data_dir, entry, verify_inputs=True, catalog=catalog) != report:
            raise HealthProcessingError("Unified generation changed during health processing")
    except UnifiedDatasetError as exc:
        raise HealthProcessingError(str(exc)) from exc
    return _ProcessingInputSnapshot(
        payloads, sources, times,
        completeness, context, evidence_files,
        frozenset((item["file"], item["rloc16"])
                  for item in report["coverage"].get("tablesNotProvided", ())),
        rest_diagnostics,
        rest_child_identities,
        unresolved_rest_children,
        source_states,
    )


def _check_facts(
    inputs: _ProcessingInputSnapshot, devices: tuple[DeviceSample, ...],
    roster_facts: tuple[RosterFact, ...],
) -> CheckFacts:
    ha_available: dict[str, bool] = {}
    for record in _records(inputs.payloads.get(HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME)):
        available = record.get("available")
        try:
            device_id = device_id_from_ext_address(get_canonical_ext_address(record))
        except ValueError:
            continue
        if isinstance(available, bool):
            ha_available[device_id] = available or ha_available.get(device_id, False)
    return build_check_facts(
        source_states=inputs.source_states or {},
        observed_device_ids=(device.device_id for device in devices),
        roster_facts=roster_facts,
        source_times={source.filename: source.source_observed_at for source in inputs.sources},
        ha_available=ha_available,
    )


def build_check(
    data_dir: Path, *, dataset_id: str = CHECK_DATASET_ID, allow_partial: bool = True,
    processing_time: datetime | None = None,
) -> HealthCheck:
    """Read cached evidence into one check. Nothing is stored."""
    manifest = load_health_manifest()
    dataset = manifest.dataset(dataset_id)
    now = processing_time or datetime.now(timezone.utc)
    inputs = _read_unified_inputs(data_dir, dataset, allow_partial, now)
    identity = inputs.payloads[dataset.health_profile.identity_file]
    network_id = network_id_from_ext_pan_id(identity["extPanId"])
    network_name = identity.get("networkName")
    sample_dataset = replace(dataset, files=tuple(sorted(inputs.evidence_files)))
    evidence = {filename: inputs.payloads[filename] for filename in sample_dataset.files}
    devices, relationships, metrics = _normalize_samples(
        sample_dataset, evidence, inputs.tables_not_provided, inputs.rest_child_identities
    )
    controller_snapshot_files = {
        item["filename"] for item in inputs.unified_context.get("sourceTimeProvenance", ())
        if item.get("sourceObservationKind") == "controller-snapshot"
    }
    roster_facts = tuple(
        fact
        for filename in sample_dataset.files
        for record in _records(evidence[filename])
        for fact in extract_roster_facts(record, filename=filename, dataset=dataset,
                                         policy=manifest.roster_policy,
                                         evidence_files=inputs.evidence_files)
        if not (filename in controller_snapshot_files and fact.value_class == "transient")
    )
    sources = tuple(sorted(inputs.sources, key=lambda item: item.filename))
    source_set_digest = digest([
        dict(filename=source.filename, digest=source.digest, kind=source.kind,
             state=source.state, sourceObservedAt=source.source_observed_at)
        for source in sources
    ])
    observed_at = datetime.fromtimestamp(max(inputs.mtimes) / 1_000_000_000, timezone.utc).isoformat()
    # The ID covers everything that can change the stored samples. Changing it would store
    # checks that are already in the database a second time.
    parts = [
        dataset.datasource_id, dataset.dataset_id, network_id, observed_at, source_set_digest,
        SAMPLE_CONTRACT, inputs.unified_context["recipeContractDigest"],
        inputs.unified_context["reportContractDigest"],
    ]
    if inputs.unified_context.get("sourceTimeProvenanceDigest"):
        parts.append(inputs.unified_context["sourceTimeProvenanceDigest"])
    if inputs.rest_diagnostics is not None or inputs.unified_context.get("restChildTableCoverage"):
        parts.append(digest({
            "restDiagnostics": inputs.rest_diagnostics,
            "restChildTableCoverage": inputs.unified_context.get("restChildTableCoverage"),
            "unresolvedRestChildIdentities": inputs.unresolved_rest_children,
            "restChildIdentities": [
                [parent, child_id, ext]
                for (parent, child_id), ext in sorted((inputs.rest_child_identities or {}).items())
            ],
        }))
    observation = Observation(
        observation_id="observation:" + hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()[:24],
        datasource_id=dataset.datasource_id,
        dataset_id=dataset.dataset_id,
        network_id=network_id,
        network_name=network_name if isinstance(network_name, str) else None,
        observed_at=observed_at,
        ingested_at=now.isoformat(),
        completeness=inputs.completeness,
        source_set_digest=source_set_digest,
        sources=sources,
        devices=devices,
        relationships=relationships,
        metrics=metrics,
    )
    return HealthCheck(observation, _check_facts(inputs, devices, roster_facts), roster_facts)


def process_check(
    data_dir: Path, store: SQLiteHealthStore, *, processing_time: datetime | None = None,
) -> tuple[HealthCheck, bool]:
    """Store one check from the combined dataset. The flag tells whether it is new."""
    check = build_check(data_dir, processing_time=processing_time)
    return check, store.save_check(
        check.observation, check.facts, roster_facts=check.roster_facts,
    )
