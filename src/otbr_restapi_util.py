from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import random
import re
import time

from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead, RemoteDisconnected
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen
from uuid import UUID

from td_device_fields import is_placeholder_ext_address
from td_network_identity import all_thread_nodes_group, canonical_ext_pan_id, parse_mesh_local_network
from td_record_merge import value_is_empty
from td_restapi_diagnostic_recovery import (
    _NETWORK_DIAGNOSTIC_TYPE_ALIASES,
    _NETWORK_DIAGNOSTIC_TYPE_IDS,
    _RLOC16_CHILD_MASK,
    _child_rloc_destination,
    _diagnostic_identity_view,
    _format_rloc16,
    _parse_child_id,
    _parse_rloc16,
    _parse_router_rloc16,
    _expansion_target_resolved,
    _usable_ext_address,
    reconcile_rest_diagnostics,
)

# Reference: https://github.com/openthread/ot-br-posix/blob/main/src/rest/openapi.yaml

OT_REST_LISTEN_ADDR_ENV =  "OT_REST_LISTEN_ADDR" # Environment variable name for OTBR REST API listen address
OT_REST_LISTEN_ADDR_DEFAULT =  "0.0.0.0" # Default listen address for OTBR REST API (all interfaces)

OT_REST_LISTEN_PORT_ENV =  "OT_REST_LISTEN_PORT" # Environment variable name for OTBR REST API listen port
OT_REST_LISTEN_PORT_DEFAULT =  8081 # Default listen port for OTBR REST API

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8081
DEFAULT_TIMEOUT = 10
DEFAULT_RETRIES = 3
DEFAULT_ACCEPT = "application/vnd.api+json"

# Action polling defaults
ACTION_POLL_INTERVAL_DEFAULT = 2.0
ACTION_POLL_TIMEOUT_DEFAULT = 120.0

# Device-collection workflow defaults
DEVICE_COLLECTION_DEFAULT_DEVICE_COUNT = 255
DEVICE_COLLECTION_DEFAULT_MAX_AGE = 60
DEVICE_COLLECTION_DEFAULT_MAX_RETRIES = 2
DEVICE_COLLECTION_DEFAULT_TASK_TIMEOUT = 30
DEVICE_COLLECTION_DEFAULT_POLL_INTERVAL = 2.0
DEVICE_COLLECTION_DEFAULT_POLL_TIMEOUT = 36.0

# Diagnostics workflow defaults
DIAGNOSTICS_DEFAULT_DEVICE_COUNT = 255
DIAGNOSTICS_DEFAULT_TASK_TIMEOUT = 15
DIAGNOSTICS_DEFAULT_POLL_INTERVAL = 2.0
DIAGNOSTICS_DEFAULT_POLL_TIMEOUT = 20.0
MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS = 512
_MULTICAST_RETRIEVAL_TIMEOUT = 60.0

# Mesh diagnostics workflow defaults
MESH_DIAGNOSTICS_DEFAULT_TASK_TIMEOUT = 15
MESH_DIAGNOSTICS_DEFAULT_POLL_INTERVAL = 2.0
MESH_DIAGNOSTICS_DEFAULT_POLL_TIMEOUT = 20.0

# Energy-scan workflow defaults
ENERGY_SCAN_DEFAULT_POLL_INTERVAL = 2.0
ENERGY_SCAN_DEFAULT_POLL_TIMEOUT = 20.0

# HTTP retry backoff defaults
RETRY_BACKOFF_BASE = 2
RETRY_BACKOFF_MAX = 8.0
RETRY_JITTER_DEFAULT = 0.0
RETRYABLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})
RETRYABLE_STATUS_CODES = frozenset({408, 429, 500, 502, 503, 504})
_BODY_READ_ERRORS = (IncompleteRead, RemoteDisconnected, TimeoutError, ConnectionError)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl) -> None:
        return None


_open_same_endpoint = build_opener(_NoRedirect()).open


SENSITIVE_BODY_KEY_MARKERS = (
    "credential",
    "networkkey",
    "passphrase",
    "password",
    "pskc",
    "pskd",
    "secret",
    "token",
)
JSON_CONTENT_TYPES = {
    "application/json",
    "application/vnd.api+json",
}
SENSITIVE_VALUE_REDACTION = "[Redacted]"
SENSITIVE_TEXT_VALUE_PATTERN = re.compile(
    r"(?i)([\"']?\b(?:credential|network[\s_-]*key|passphrase|password|"
    r"pskc|pskd|secret|token)\b[\"']?\s*[:=]\s*)([\"']?)"
    r"([^\"'\s,;}]+)([\"']?)"
)
THREAD_SECRET_TEXT_VALUE_PATTERN = re.compile(
    r"(?i)([\"']?\b(?:credential|passphrase|password|pskd|secret|token)"
    r"\b[\"']?\s*[:=]\s*)([\"']?)([^\"'\s,;}]+)([\"']?)"
)


def redact_sensitive_payload(
    payload: Any,
    *,
    replacement: str = SENSITIVE_VALUE_REDACTION,
    reveal_thread_secrets: bool = False,
) -> Any:
    """Return a copy with values for sensitive keys recursively redacted."""
    sensitive_markers = SENSITIVE_BODY_KEY_MARKERS
    if reveal_thread_secrets:
        sensitive_markers = tuple(
            marker
            for marker in sensitive_markers
            if marker not in {"networkkey", "pskc"}
        )
    if isinstance(payload, dict):
        redacted = {}
        for key, value in payload.items():
            normalized_key = str(key).replace("_", "").replace("-", "").lower()
            redacted[key] = replacement if any(
                marker in normalized_key for marker in sensitive_markers
            ) else redact_sensitive_payload(
                value,
                replacement=replacement,
                reveal_thread_secrets=reveal_thread_secrets,
            )
        return redacted
    if isinstance(payload, list):
        return [
            redact_sensitive_payload(
                value,
                replacement=replacement,
                reveal_thread_secrets=reveal_thread_secrets,
            )
            for value in payload
        ]
    return payload


def redact_sensitive_text(
    text: str, *, reveal_thread_secrets: bool = False
) -> str:
    """Redact sensitive fields in JSON or labeled plain-text diagnostics."""
    decoder = json.JSONDecoder()
    fragments: list[str] = []
    cursor = 0
    search_from = 0
    while search_from < len(text):
        candidates = (
            index
            for index in (
                text.find("{", search_from),
                text.find("[", search_from),
            )
            if index >= 0
        )
        opening = min(candidates, default=-1)
        if opening < 0:
            break
        try:
            payload, end = decoder.raw_decode(text, opening)
        except json.JSONDecodeError:
            search_from = opening + 1
            continue
        fragments.append(text[cursor:opening])
        fragments.append(
            json.dumps(
                redact_sensitive_payload(
                    payload, reveal_thread_secrets=reveal_thread_secrets
                ),
                ensure_ascii=False,
            )
        )
        cursor = end
        search_from = end
    fragments.append(text[cursor:])
    rendered = "".join(fragments)
    pattern = (
        THREAD_SECRET_TEXT_VALUE_PATTERN
        if reveal_thread_secrets
        else SENSITIVE_TEXT_VALUE_PATTERN
    )
    return pattern.sub(r"\1\2[Redacted]\4", rendered)


def resolve_default_rest_host(env: Mapping[str, str] | None = None) -> str:
    """Resolve the OTBR REST API host from environment or fallback default."""
    env_map = os.environ if env is None else env
    value = env_map.get(OT_REST_LISTEN_ADDR_ENV)
    if value is None:
        return DEFAULT_HOST
    normalized = value.strip()
    return normalized or DEFAULT_HOST


def resolve_default_rest_port(env: Mapping[str, str] | None = None) -> int:
    """Resolve the OTBR REST API port from environment or fallback default."""
    env_map = os.environ if env is None else env
    value = env_map.get(OT_REST_LISTEN_PORT_ENV)
    if value is None:
        return DEFAULT_PORT
    normalized = value.strip()
    if not normalized:
        return DEFAULT_PORT
    try:
        return int(normalized)
    except ValueError:
        return DEFAULT_PORT


@dataclass(frozen=True)
class _MeshDeviceAttempt:
    item: dict[str, Any] | None
    status: str
    attempted_types: list[list[str | int]]
    successful_types: list[list[str | int]]
    mesh_coverage: list[str]
    responsive: bool
    basic_responsive: bool
    diagnostic_ids: list[str]
    actions: list[Any]
    attempt_errors: list[dict[str, Any]]
    elapsed: float


@dataclass
class _ModeAwareDiagnosticOutcome:
    context: dict[str, Any] | None
    status: str
    attempted_types: list[list[str | int]]
    attempt_errors: list[dict[str, Any]]
    passes: list[dict[str, Any]]
    selected_pass: str | None
    selected_types: list[str | int] | None
    retry_recovered: bool
    error: OTBRClientError | None


def _diagnostic_attempt_error(exc: OTBRClientError) -> dict[str, Any]:
    return {
        "type": type(exc).__name__,
        "message": str(exc),
        "actionId": getattr(exc, "action_id", None),
        "actionStatus": getattr(exc, "status", None),
    }


def _merge_mesh_context(
    merged: dict[str, Any] | None,
    context: Mapping[str, Any],
    device_id: str,
) -> tuple[dict[str, Any], str | None, Any]:
    item = context.get("item")
    if not isinstance(item, Mapping):
        raise OTBRInvalidResponseError(
            f"Diagnostic result for device {device_id} is not an object"
        )
    if merged is None:
        merged = dict(item)
    else:
        for key, value in item.items():
            if key not in {"id", "created", "type"} or key not in merged:
                merged[key] = value
    diagnostic_id = context.get("diagnosticId")
    return (
        merged,
        diagnostic_id if isinstance(diagnostic_id, str) else None,
        context.get("action"),
    )


@dataclass(frozen=True)
class OTBRErrorDetail:
    title: str
    status: int | None = None
    detail: str | None = None
    links: Any | None = None


class OTBRClientError(Exception):
    """Base exception for OTBR REST client failures."""


class OTBRConnectionError(OTBRClientError):
    """Raised when the OTBR server cannot be reached."""


class OTBRInvalidResponseError(OTBRClientError):
    """Raised when the OTBR server returns an unexpected payload."""


class OTBRUsageError(OTBRClientError):
    """Raised when client-side input is invalid before any request is sent."""


class OTBRHTTPError(OTBRClientError):
    """Raised when the OTBR server returns an HTTP error status."""

    def __init__(
        self,
        status_code: int,
        reason: str,
        url: str,
        errors: Sequence[OTBRErrorDetail] | None = None,
        payload: Any | None = None,
        body: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.reason = reason
        self.url = url
        self.errors = list(errors or [])
        self.payload = payload
        self.body = body

        message = f"HTTP {status_code} {reason} for {url}"
        if self.errors:
            detail_parts = []
            for error in self.errors:
                segment = error.title
                if error.detail:
                    segment = f"{segment}: {error.detail}"
                detail_parts.append(segment)
            message = f"{message} ({'; '.join(detail_parts)})"

        super().__init__(message)


# ---------------------------------------------------------------------------
# Action Lifecycle Exception Types
# ---------------------------------------------------------------------------

class OTBRActionError(OTBRClientError):
    """Base for action execution errors."""

    def __init__(self, message: str, action_id: str, status: str, action: Any = None) -> None:
        self.action_id = action_id
        self.status = status
        self.action = action
        super().__init__(message)


class OTBRActionFailedError(OTBRActionError):
    """Raised when an action reaches status 'failed' or 'stopped'."""


class OTBRActionTimeoutError(OTBRActionError):
    """Raised when wait_for_action() exceeds its wall-clock timeout."""


class OTBRActionDisappearedError(OTBRActionError):
    """Raised when an enqueued action is no longer available from OTBR."""


class OTBRIndeterminateEnqueueError(OTBRClientError):
    """Raised when OTBR may have accepted an action but returned no usable response."""

    def __init__(self, message: str, cause: OTBRClientError) -> None:
        self.cause = cause
        super().__init__(message)


def _normalize_batch_devices(
    device_ids: Sequence[str | Mapping[str, Any]],
    on_rejected: Callable[[object, float, str], None] | None = None,
) -> tuple[
    list[tuple[str, str | None, object | None, object | None]],
    list[dict[str, Any]],
]:
    normalized_devices: list[tuple[str, str | None, object | None, object | None]] = []
    device_results: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for device in device_ids:
        started = time.monotonic() if on_rejected is not None else 0.0
        if isinstance(device, Mapping):
            device_id = device.get("id") or device.get("extAddress")
            role = device.get("role")
            mode = device.get("mode")
            ml_eid_iid = device.get("mlEidIid")
        else:
            device_id = device
            role = None
            mode = None
            ml_eid_iid = None
        if not isinstance(device_id, str) or not re.fullmatch(
            r"[0-9a-fA-F]{16}", device_id
        ):
            device_results.append(
                {
                    "deviceId": device_id,
                    "role": role,
                    "status": "malformed",
                    "error": "device ID must be a 16-character hexadecimal extAddress",
                }
            )
            if on_rejected is not None:
                on_rejected(device_id, time.monotonic() - started, "malformed")
            continue
        normalized_id = device_id.lower()
        if normalized_id in seen_ids:
            device_results.append(
                {
                    "deviceId": device_id,
                    "role": role,
                    "status": "skipped",
                    "error": "duplicate device ID",
                }
            )
            if on_rejected is not None:
                on_rejected(device_id, time.monotonic() - started, "skipped")
            continue
        seen_ids.add(normalized_id)
        normalized_devices.append(
            (
                device_id,
                str(role).lower() if role else None,
                mode,
                ml_eid_iid,
            )
        )

    return normalized_devices, device_results


def _has_unresolved_extended_iid(
    ml_eid_iid: object | None,
    destination_type: str,
) -> bool:
    return (
        destination_type == DestinationType.EXTENDED
        and isinstance(ml_eid_iid, str)
        and ml_eid_iid == "0000000000000000"
    )


def _classify_child_mode(
    mode: object | None,
) -> tuple[str, str | None]:
    if mode is None:
        return "unknown", "missing"
    if not isinstance(mode, Mapping):
        return "unknown", "malformed"

    classifications: list[str] = []
    full_thread_device = mode.get("fullThreadDevice")
    if "fullThreadDevice" in mode:
        if type(full_thread_device) is not bool:
            return "unknown", "malformed"
        classifications.append("ftd" if full_thread_device else "mtd")

    device_type = mode.get("device")
    if "device" in mode:
        if not isinstance(device_type, str) or device_type.upper() not in {
            "FTD",
            "MTD",
        }:
            return "unknown", "malformed"
        classifications.append(device_type.lower())

    if not classifications:
        return "unknown", "missing"
    if any(value != classifications[0] for value in classifications[1:]):
        return "unknown", "conflicting"
    return classifications[0], None


_KNOWN_TERMINAL_DIAGNOSTIC_ERRORS = (OTBRActionFailedError, OTBRInvalidResponseError)
_KNOWN_TERMINAL_DIAGNOSTIC_ERROR_NAMES = frozenset(
    cls.__name__ for cls in _KNOWN_TERMINAL_DIAGNOSTIC_ERRORS
)
RLOC_EXPANSION_PROGRESS_PREFIX = "rloc:"


class _RlocIdentityError(OTBRInvalidResponseError):
    """Raised when an RLOC diagnostic response does not identify the requested child."""

    def __init__(self, message: str, reason_code: str) -> None:
        self.reason_code = reason_code
        super().__init__(message)


@dataclass
class _RlocExpansionTarget:
    destination: str
    rloc16: int
    parent_ext_address: str | None
    parent_rloc16: int
    child_id: int
    child_mode: object
    status: str | None = None
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    covered_ext_address: str | None = None


def _with_child_table_tlv(types: Sequence[str | int]) -> list[str | int]:
    requested = list(types)
    if DIAG_TLV_CHILD_TABLE in requested or 16 in requested:
        return requested
    return [*requested, DIAG_TLV_CHILD_TABLE]


def _is_unresolved_action_error(error_type: object) -> bool:
    return (
        isinstance(error_type, str)
        and error_type not in _KNOWN_TERMINAL_DIAGNOSTIC_ERROR_NAMES
    )


def _base_sweep_has_unresolved_action(
    device_results: Sequence[Mapping[str, Any]],
) -> bool:
    for record in device_results:
        error = record.get("error")
        if isinstance(error, Mapping) and _is_unresolved_action_error(
            error.get("type")
        ):
            return True
        for attempt_error in record.get("attemptErrors") or []:
            if isinstance(attempt_error, Mapping) and _is_unresolved_action_error(
                attempt_error.get("type")
            ):
                return True
    return False


def _derive_child_rloc_targets(
    items: Sequence[Any],
    device_results: Sequence[Mapping[str, Any]],
) -> tuple[list[_RlocExpansionTarget], list[dict[str, Any]], int]:
    """Freeze one-level child RLOC targets from current-run parent responses."""
    issues: list[dict[str, Any]] = []
    covered: dict[int, set[str]] = {}
    parents: list[tuple[str | None, int, list[Any]]] = []
    parent_exts: dict[int, set[str | None]] = {}

    for record in device_results:
        if record.get("role") == "child":
            continue
        if (
            record.get("status") == "failed"
            or record.get("skipReasonCode") == "unresolved_mesh_local_iid"
        ):
            issues.append(
                {
                    "code": "parent_unavailable",
                    "deviceId": record.get("deviceId"),
                    "role": record.get("role"),
                    "status": record.get("status"),
                    "skipReasonCode": record.get("skipReasonCode"),
                }
            )

    for index, item in enumerate(items):
        view = _diagnostic_identity_view(item)
        ext_address = _usable_ext_address(view.get("extAddress"))
        raw_rloc16 = view.get("rloc16")
        any_rloc16 = _parse_rloc16(raw_rloc16)
        if ext_address is not None and any_rloc16 is not None:
            covered.setdefault(any_rloc16, set()).add(ext_address)
        context = {
            "itemIndex": index,
            "extAddress": view.get("extAddress"),
            "rloc16": raw_rloc16,
        }
        if "childTable" not in view:
            if any_rloc16 is None:
                issues.append({"code": "parent_evidence_unavailable", **context})
            elif not any_rloc16 & _RLOC16_CHILD_MASK:
                issues.append({"code": "parent_child_table_missing", **context})
            continue
        parent_rloc16, reason = _parse_router_rloc16(raw_rloc16)
        if parent_rloc16 is None:
            issues.append({"code": reason, **context})
            continue
        table = view.get("childTable")
        if not isinstance(table, list):
            issues.append({"code": "malformed_child_table", **context})
            continue
        parents.append((ext_address, parent_rloc16, table))
        parent_exts.setdefault(parent_rloc16, set()).add(ext_address)

    conflicted_parents = {
        rloc16 for rloc16, exts in parent_exts.items() if len(exts) > 1
    }
    for rloc16 in sorted(conflicted_parents):
        issues.append(
            {
                "code": "conflicting_parent_identity",
                "parentRloc16": _format_rloc16(rloc16),
                "parentExtAddresses": sorted(
                    ext or "" for ext in parent_exts[rloc16]
                ),
            }
        )

    targets: dict[int, _RlocExpansionTarget] = {}
    for parent_ext, parent_rloc16, table in parents:
        for entry_index, entry in enumerate(table):
            child_id = (
                _parse_child_id(entry.get("childId"))
                if isinstance(entry, Mapping)
                else None
            )
            if child_id is None:
                issues.append(
                    {
                        "code": "invalid_child_entry",
                        "parentExtAddress": parent_ext,
                        "parentRloc16": _format_rloc16(parent_rloc16),
                        "entryIndex": entry_index,
                        "childId": (
                            entry.get("childId")
                            if isinstance(entry, Mapping)
                            else None
                        ),
                    }
                )
                continue
            child_mode = entry.get("mode")
            child_rloc16, destination = _child_rloc_destination(
                parent_rloc16, child_id
            )
            existing = targets.get(child_rloc16)
            if existing is None:
                target = _RlocExpansionTarget(
                    destination=destination,
                    rloc16=child_rloc16,
                    parent_ext_address=parent_ext,
                    parent_rloc16=parent_rloc16,
                    child_id=child_id,
                    child_mode=(
                        dict(child_mode)
                        if isinstance(child_mode, Mapping)
                        else child_mode
                    ),
                )
                if parent_rloc16 in conflicted_parents:
                    target.status = "conflict"
                    target.conflicts.append({"code": "conflicting_parent_identity"})
                targets[child_rloc16] = target
                continue
            if existing.parent_ext_address != parent_ext:
                existing.status = "conflict"
                existing.conflicts.append(
                    {
                        "code": "conflicting_parent_identity",
                        "parentExtAddress": parent_ext,
                    }
                )
            elif existing.child_mode != child_mode:
                existing.status = "conflict"
                existing.conflicts.append(
                    {"code": "conflicting_child_mode", "childMode": child_mode}
                )

    for target in targets.values():
        if target.status is not None:
            continue
        covering = covered.get(target.rloc16)
        if covering:
            target.status = "covered"
            target.covered_ext_address = sorted(covering)[0]

    parent_count = len(
        {rloc16 for _ext, rloc16, _table in parents} - conflicted_parents
    )
    return list(targets.values()), issues, parent_count


@dataclass(frozen=True)
class ActionTimingPolicy:
    task_timeout: int
    poll_interval: float
    poll_timeout: float

    @staticmethod
    def minimum_poll_timeout(task_timeout: int, poll_interval: float) -> float:
        return task_timeout + max(5.0, 0.2 * task_timeout, 2.0 * poll_interval)

    @classmethod
    def resolve(
        cls,
        *,
        task_timeout: int,
        poll_interval: float,
        poll_timeout: float | None,
    ) -> "ActionTimingPolicy":
        if task_timeout <= 0:
            raise OTBRUsageError("task_timeout must be greater than zero")
        if poll_interval <= 0:
            raise OTBRUsageError("poll_interval must be greater than zero")
        minimum = cls.minimum_poll_timeout(task_timeout, poll_interval)
        resolved_timeout = minimum if poll_timeout is None else poll_timeout
        if resolved_timeout < minimum:
            raise OTBRUsageError(
                f"poll_timeout must be at least {minimum:g}s for "
                f"task_timeout={task_timeout}s and poll_interval={poll_interval:g}s"
            )
        return cls(task_timeout, poll_interval, resolved_timeout)


DISCOVERY_TIMING_POLICY = ActionTimingPolicy(30, 2.0, 36.0)
ROUTER_DIAGNOSTIC_TIMING_POLICY = ActionTimingPolicy(15, 2.0, 20.0)
CHILD_DIAGNOSTIC_TIMING_POLICY = ActionTimingPolicy(30, 2.0, 36.0)


# ---------------------------------------------------------------------------
# TLV Catalog & Protocol Constants
# ---------------------------------------------------------------------------

# 1.1 – Standard network-diagnostic TLV name constants (mirrors diagnostic_types.hpp)
DIAG_TLV_EXT_ADDRESS = "extAddress"        # TLV 0
DIAG_TLV_RLOC16 = "rloc16"             # TLV 1
DIAG_TLV_MODE = "mode"               # TLV 2
DIAG_TLV_TIMEOUT = "timeout"            # TLV 3 (omittable)
DIAG_TLV_CONNECTIVITY = "connectivity"       # TLV 4
DIAG_TLV_ROUTE = "route"              # TLV 5
DIAG_TLV_LEADER_DATA = "leaderData"         # TLV 6
DIAG_TLV_NETWORK_DATA = "networkData"        # TLV 7
DIAG_TLV_IPV6_ADDRESSES = "ipv6Addresses"      # TLV 8
DIAG_TLV_MAC_COUNTERS = "macCounters"        # TLV 9 (resettable)
DIAG_TLV_BATTERY_LEVEL = "batteryLevel"       # TLV 14 (omittable)
DIAG_TLV_SUPPLY_VOLTAGE = "supplyVoltage"      # TLV 15 (omittable)
DIAG_TLV_CHILD_TABLE = "childTable"         # TLV 16
DIAG_TLV_CHANNEL_PAGES = "channelPages"       # TLV 17
DIAG_TLV_MAX_CHILD_TIMEOUT = "maxChildTimeout"    # TLV 19 (omittable)
DIAG_TLV_LDEV_ID_SUBJECT = "lDevIdSubject"      # TLV 20
DIAG_TLV_IDEV_ID_CERT = "iDevIdCert"         # TLV 21
DIAG_TLV_EUI = "eui"                 # TLV 23
DIAG_TLV_THREAD_VERSION = "threadVersion"  # TLV 24
DIAG_TLV_VENDOR_NAME = "vendorName"         # TLV 25
DIAG_TLV_VENDOR_MODEL = "vendorModel"        # TLV 26
DIAG_TLV_VENDOR_SW_VERSION = "vendorSwVersion"    # TLV 27
DIAG_TLV_THREAD_STACK_VER = "threadStackVersion"  # TLV 28
DIAG_TLV_MLE_COUNTERS = "mleCounters"        # TLV 34 (resettable)

# Mesh-diagnostic query TLVs (require additional otMeshDiag round-trip, slower)
DIAG_TLV_CHILDREN = "children"           # TLV 29
DIAG_TLV_CHILD_IPV6_ADDRS = "childIpv6Addresses"  # TLV 30
DIAG_TLV_ROUTER_NEIGHBORS = "routerNeighbors"    # TLV 31

# 1.2 – Recommended TLV preset lists

# Comprehensive set for per-device diagnostics (no mesh-diag query types)
RECOMMENDED_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
    DIAG_TLV_MAC_COUNTERS,
    DIAG_TLV_MLE_COUNTERS,
    DIAG_TLV_CHILD_TABLE,
    DIAG_TLV_THREAD_STACK_VER,
    DIAG_TLV_EUI,
    DIAG_TLV_THREAD_VERSION,
    DIAG_TLV_VENDOR_NAME,
    DIAG_TLV_VENDOR_MODEL,
    DIAG_TLV_VENDOR_SW_VERSION,
    DIAG_TLV_CONNECTIVITY,
    DIAG_TLV_ROUTE,
    DIAG_TLV_LEADER_DATA
#    DIAG_TLV_CHANNEL_PAGES,
]

# Includes mesh-diag query types for full topology detail (slower)
FULL_DIAGNOSTIC_TLVS: list[str] = RECOMMENDED_DIAGNOSTIC_TLVS + [
    DIAG_TLV_CHILDREN,
    DIAG_TLV_CHILD_IPV6_ADDRS,
    DIAG_TLV_ROUTER_NEIGHBORS,
]

# Lightweight set that retains optional implementation identity.
MINIMAL_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
    DIAG_TLV_EUI,
    DIAG_TLV_THREAD_STACK_VER,
]

# Lowest-risk response check, aligned with the OTBR CLI basic bucket.
BASIC_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
]

MULTICAST_DIAGNOSTIC_TLV_LADDER = (
    ("L1", (*BASIC_DIAGNOSTIC_TLVS, DIAG_TLV_EUI)),
    ("L2", tuple(BASIC_DIAGNOSTIC_TLVS)),
    ("L3", tuple(tlv for tlv in BASIC_DIAGNOSTIC_TLVS if tlv != DIAG_TLV_IPV6_ADDRESSES)),
)

ROUTER_MEDIUM_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
    DIAG_TLV_CHILD_TABLE,
    DIAG_TLV_MAC_COUNTERS,
]

CHILD_DETAILED_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
    DIAG_TLV_MAC_COUNTERS,
    DIAG_TLV_THREAD_STACK_VER,
    DIAG_TLV_MLE_COUNTERS,
]

CHILD_MEDIUM_DIAGNOSTIC_TLVS: list[str] = [
    DIAG_TLV_EXT_ADDRESS,
    DIAG_TLV_RLOC16,
    DIAG_TLV_MODE,
    DIAG_TLV_IPV6_ADDRESSES,
    DIAG_TLV_MAC_COUNTERS,
]

# Mesh-diagnostic TLVs as a frozenset for validation
MESH_DIAGNOSTIC_TLVS: frozenset[str] = frozenset({
    DIAG_TLV_CHILDREN,
    DIAG_TLV_CHILD_IPV6_ADDRS,
    DIAG_TLV_ROUTER_NEIGHBORS,
})

# Only these TLVs can be reset via resetNetworkDiagCounterTask (server enforces this)
RESETTABLE_DIAGNOSTIC_TLVS: frozenset[str] = frozenset({
    DIAG_TLV_MAC_COUNTERS,   # TLV 9
    DIAG_TLV_MLE_COUNTERS,   # TLV 34
})

# 1.3 – Protocol string constants


class ActionStatus:
    PENDING = "pending"
    ACTIVE = "active"
    COMPLETED = "completed"
    STOPPED = "stopped"
    FAILED = "failed"
    ALL = frozenset({PENDING, ACTIVE, COMPLETED, STOPPED, FAILED})
    # addThreadDeviceTask-specific
    UNDISCOVERED = "undiscovered"
    ATTEMPTED = "attempted"

    TERMINAL: frozenset[str] = frozenset({COMPLETED, STOPPED, FAILED})


class DestinationType:
    EXTENDED   = "extended"  # extAddress, 16-char hex — wire value: "extended"
    ML_EID_IID = "mleid"     # Mesh-Local EID IID, 16-char hex — wire value: "mleid"
    RLOC       = "rloc"      # RLOC16, 6-char hex (e.g. "f000") — wire value: "rloc"
    IPV6       = "ipv6"


class DeviceType:
    THREAD_DEVICE = "threadDevice"
    THREAD_BORDER_ROUTER = "threadBorderRouter"


class DiagnosticType:
    NETWORK_DIAGNOSTICS = "networkDiagnostics"
    ENERGY_SCAN_REPORT = "energyScanReport"


class ActionType:
    ADD_THREAD_DEVICE        = "addThreadDeviceTask"
    GET_NETWORK_DIAGNOSTIC   = "getNetworkDiagnosticTask"
    RESET_DIAG_COUNTERS      = "resetNetworkDiagCounterTask"
    GET_ENERGY_SCAN          = "getEnergyScanTask"
    UPDATE_DEVICE_COLLECTION = "updateDeviceCollectionTask"
    # discoverThreadNetworksTask — listed as TODO in openapi.yaml; not yet implemented on server


@dataclass(frozen=True)
class ActionResultRefs:
    kind: Literal["many", "one", "absent"]
    ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class MulticastScope:
    mesh_local_prefix: str | None
    ext_pan_id: str | None
    ext_pan_id_invalid: bool
    active_timestamp: dict[str, int | bool] = field(default_factory=dict)

    def metadata(self) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        if self.mesh_local_prefix is not None:
            fields["meshLocalPrefix"] = self.mesh_local_prefix
        if self.ext_pan_id is not None:
            fields["extPanId"] = self.ext_pan_id
        if self.ext_pan_id_invalid:
            fields["extPanIdStatus"] = "invalid"
        if self.active_timestamp:
            fields["activeTimestamp"] = self.active_timestamp
        return fields

    def compare(self, after: MulticastScope) -> str | None:
        if self.mesh_local_prefix is None or after.mesh_local_prefix is None:
            return "network-scope-unverified"
        if self.mesh_local_prefix != after.mesh_local_prefix or (
            self.ext_pan_id is not None and after.ext_pan_id is not None
            and self.ext_pan_id != after.ext_pan_id
        ):
            return "network-scope-changed"
        if self.ext_pan_id_invalid or after.ext_pan_id_invalid or self.ext_pan_id != after.ext_pan_id:
            return "network-scope-unverified"
        return None


@dataclass
class MulticastLevelResult:
    level: str
    types: list[str]
    outcome: str = "not-run"
    reason: str | None = None
    exit_code: int = 0
    elapsed_s: float = 0.0
    post_attempted: bool = False
    action_id: str | None = None
    action: dict[str, Any] | None = None
    result_ids: tuple[str, ...] = ()
    items: list[dict[str, Any]] = field(default_factory=list)
    diagnostic_documents: list[dict[str, Any]] = field(default_factory=list)
    unretrieved: list[dict[str, str]] = field(default_factory=list)
    invalid: list[dict[str, str]] = field(default_factory=list)

    def finish(self, outcome: str, exit_code: int = 0, reason: str | None = None) -> None:
        self.outcome, self.exit_code, self.reason = outcome, exit_code, reason

    @property
    def stops_ladder(self) -> bool:
        return self.outcome in _MULTICAST_STOP_OUTCOMES


_MULTICAST_STOP_OUTCOMES = frozenset({
    "server-busy", "contention-check-failed", "poll-timeout",
    "action-status-unverified", "submit-indeterminate",
})


# ---------------------------------------------------------------------------
# Sentinel used by _resolve_raw: means "use instance default_raw, not an explicit value"
_RAW_UNSET = object()


class OTBRRestApiClient:
    """Minimal OTBR REST client with flattened JSON:API responses by default."""

    def __init__(
        self,
        host: str | None = None,
        port: int | None = None,
        base_url: str | None = None,
        timeout: int = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
        accept: str = DEFAULT_ACCEPT,
        user_agent: str = "td-otbr-restapi-client/1.0",
        default_raw: bool = False,
        retry_backoff_max: float = RETRY_BACKOFF_MAX,
        retry_jitter: float = RETRY_JITTER_DEFAULT,
        log_thread_secrets: bool = False,
    ) -> None:
        resolved_host = resolve_default_rest_host() if host is None else host
        resolved_port = resolve_default_rest_port() if port is None else port
        self.base_url = (base_url or f"http://{resolved_host}:{resolved_port}").rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.accept = accept
        self.user_agent = user_agent
        self._default_raw = default_raw
        self.retry_backoff_max = max(0.0, retry_backoff_max)
        self.retry_jitter = max(0.0, retry_jitter)
        self.log_thread_secrets = log_thread_secrets

    def _response_body_for_logging(
        self, path: str, response_body: bytes, media_type: str | None
    ) -> str:
        body_text = response_body.decode("utf-8", errors="replace")
        is_json = media_type in JSON_CONTENT_TYPES or body_text.lstrip().startswith(
            ("{", "[")
        )
        if not self.log_thread_secrets and not is_json and path.endswith(
            ("/node/dataset/active", "/node/dataset/pending")
        ):
            return "<redacted text/plain dataset response>"
        return redact_sensitive_text(
            body_text, reveal_thread_secrets=self.log_thread_secrets
        )

    def _resolve_raw(self, raw: object) -> bool:
        """Resolve the raw parameter: if _RAW_UNSET, use the instance default_raw."""
        if raw is _RAW_UNSET:
            return self._default_raw
        return bool(raw)

    def get_node(
        self,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            "/api/node",
            query=self._build_fields_query(fields),
            raw=raw,
        )

    def get_node_state(self) -> str:
        return self._request("/node/state", accept="application/json")

    def set_node_state(self, value: str) -> Any:
        normalized = value.strip().lower()
        if normalized not in {"enable", "disable"}:
            raise OTBRUsageError("value must be 'enable' or 'disable'")
        return self._request(
            "/node/state",
            method="PUT",
            data=normalized,
            accept="application/json",
            content_type="application/json",
            raw=True,
        )

    def get_node_ba_id(self) -> str:
        return self._request("/node/ba-id", accept="application/json", raw=True)

    def get_node_rloc(self) -> str:
        return self._request("/node/rloc", accept="application/json", raw=True)

    def get_node_rloc16(self) -> int:
        return self._request("/node/rloc16", accept="application/json", raw=True)

    def get_node_ext_address(self) -> str:
        return self._request("/node/ext-address", accept="application/json", raw=True)

    def get_node_network_name(self) -> str:
        return self._request("/node/network-name", accept="application/json", raw=True)

    def get_node_leader_data(self) -> dict:
        return self._request("/node/leader-data", accept="application/json", raw=True)

    def get_node_ext_panid(self) -> str:
        return self._request("/node/ext-panid", accept="application/json", raw=True)

    def get_node_num_of_router(self) -> int:
        return self._request("/node/num-of-router", accept="application/json", raw=True)

    def get_node_coprocessor_version(self) -> str:
        return self._request("/node/coprocessor/version", accept="application/json", raw=True)

    def get_pending_dataset(self, *, plain_text: bool = False, raw: object = _RAW_UNSET) -> Any:
        raw = self._resolve_raw(raw)
        accept = "text/plain" if plain_text else "application/json"
        return self._request("/node/dataset/pending", accept=accept, raw=raw)

    def set_pending_dataset(self, dataset: Mapping[str, Any] | str) -> Any:
        if isinstance(dataset, str):
            content_type = "text/plain"
            body: Any = dataset
        else:
            content_type = "application/json"
            body = dataset
        return self._request(
            "/node/dataset/pending",
            method="PUT",
            data=body,
            accept="application/json",
            content_type=content_type,
            raw=True,
        )

    def get_commissioner_state(self) -> str:
        return self._request("/node/commissioner/state", accept="application/json", raw=True)

    def get_active_dataset(
        self, *, plain_text: bool = False, raw: object = _RAW_UNSET,
        private: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        accept = "text/plain" if plain_text else "application/json"
        if private:
            return self._request(
                "/node/dataset/active", accept=accept, raw=raw, retries=1,
                same_endpoint=True, private_response=True,
            )
        return self._request("/node/dataset/active", accept=accept, raw=raw)

    def read_multicast_scope(self, *, require_prefix: bool) -> MulticastScope:
        dataset = self.get_active_dataset(raw=True, private=True)
        if not isinstance(dataset, dict):
            raise OTBRInvalidResponseError("Expected a JSON active dataset")
        try:
            prefix = normalize_multicast_mesh_local_prefix(dataset.get("meshLocalPrefix"))
        except OTBRUsageError as exc:
            if require_prefix:
                raise OTBRInvalidResponseError("Active dataset has no valid mesh-local /64 prefix") from exc
            prefix = None

        ext_pan_id = None
        ext_pan_id_invalid = False
        if "extPanId" in dataset:
            try:
                ext_pan_id = canonical_ext_pan_id(dataset["extPanId"])
            except ValueError:
                ext_pan_id_invalid = True
        timestamp = dataset.get("activeTimestamp")
        safe_timestamp: dict[str, int | bool] = {}
        if isinstance(timestamp, dict):
            for name in ("seconds", "ticks"):
                value = timestamp.get(name)
                if type(value) is int and value >= 0:
                    safe_timestamp[name] = value
            if isinstance(timestamp.get("authoritative"), bool):
                safe_timestamp["authoritative"] = timestamp["authoritative"]
        return MulticastScope(prefix, ext_pan_id, ext_pan_id_invalid, safe_timestamp)

    def set_active_dataset(self, dataset: Mapping[str, Any] | str) -> Any:
        if isinstance(dataset, str):
            content_type = "text/plain"
            body: Any = dataset
        else:
            content_type = "application/json"
            body = dataset

        return self._request(
            "/node/dataset/active",
            method="PUT",
            data=body,
            accept="application/json",
            content_type=content_type,
            raw=True,
        )

    def list_devices(
        self,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
        with_meta: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            "/api/devices",
            query=self._build_fields_query(fields),
            raw=raw,
            with_meta=with_meta,
        )

    def get_device(
        self,
        device_id: str,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            f"/api/devices/{device_id}",
            query=self._build_fields_query(fields),
            raw=raw,
        )

    def list_diagnostics(
        self,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
        with_meta: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            "/api/diagnostics",
            query=self._build_fields_query(fields),
            raw=raw,
            with_meta=with_meta,
        )

    def get_diagnostic(
        self, diagnostics_id: str, *, raw: object = _RAW_UNSET,
        deadline: float | None = None, same_endpoint: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            f"/api/diagnostics/{diagnostics_id}", raw=raw, deadline=deadline,
            same_endpoint=same_endpoint,
        )

    def list_actions(
        self,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
        with_meta: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            "/api/actions",
            query=self._build_fields_query(fields),
            raw=raw,
            with_meta=with_meta,
        )

    def get_action(
        self,
        action_id: str,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        *,
        raw: object = _RAW_UNSET,
        deadline: float | None = None,
        same_endpoint: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        return self._request(
            f"/api/actions/{action_id}",
            query=self._build_fields_query(fields),
            raw=raw,
            deadline=deadline,
            same_endpoint=same_endpoint,
        )

    # -----------------------------------------------------------------------
    # DELETE methods
    # -----------------------------------------------------------------------

    def delete_all_actions(self) -> None:
        self._request("/api/actions", method="DELETE", raw=True)

    def delete_action(self, action_id: str) -> None:
        self._validate_non_empty_string(action_id, "action_id")
        self._request(f"/api/actions/{action_id}", method="DELETE", raw=True)

    def delete_all_devices(self) -> None:
        self._request("/api/devices", method="DELETE", raw=True)

    def delete_device(self, device_id: str) -> None:
        self._validate_non_empty_string(device_id, "device_id")
        self._request(f"/api/devices/{device_id}", method="DELETE", raw=True)

    def delete_all_diagnostics(self) -> None:
        self._request("/api/diagnostics", method="DELETE", raw=True)

    def delete_diagnostic(self, diagnostics_id: str) -> None:
        self._validate_non_empty_string(diagnostics_id, "diagnostics_id")
        self._request(f"/api/diagnostics/{diagnostics_id}", method="DELETE", raw=True)

    def factory_reset_node(self) -> None:
        """DELETE /node — performs a factory reset of the Thread node.

        WARNING: This is a destructive, irreversible operation. It wipes all
        Thread network configuration and device state on the border router.
        """
        self._request("/node", method="DELETE", raw=True)

    def enqueue_actions(
        self, tasks: Sequence[Mapping[str, Any]], *, raw: object = _RAW_UNSET,
        deadline: float | None = None, same_endpoint: bool = False,
    ) -> Any:
        raw = self._resolve_raw(raw)
        payload = {"data": list(tasks)}
        return self._request(
            "/api/actions",
            method="POST",
            data=payload,
            accept="application/vnd.api+json",
            content_type="application/vnd.api+json",
            raw=raw,
            deadline=deadline,
            same_endpoint=same_endpoint,
        )

    def enqueue_add_thread_device_task(
        self,
        *,
        pskd: str,
        eui: str | None = None,
        discerner: str | None = None,
        joiner_id: str | None = None,
        timeout: int | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        identity_fields = [value for value in (
            eui, discerner, joiner_id) if value]
        if len(identity_fields) != 1:
            raise OTBRUsageError(
                "exactly one of eui, discerner, or joiner_id is required"
            )

        self._validate_non_empty_string(pskd, "pskd")

        attributes: dict[str, Any] = {"pskd": pskd}
        if eui:
            attributes["eui"] = eui
        if discerner:
            attributes["discerner"] = discerner
        if joiner_id:
            attributes["joinerId"] = joiner_id
        if timeout is not None:
            attributes["timeout"] = timeout

        return self.enqueue_actions(
            [{"type": "addThreadDeviceTask", "attributes": attributes}],
            raw=raw,
        )

    def enqueue_get_network_diagnostic_task(
        self,
        *,
        destination: str,
        types: Sequence[str | int],
        timeout: int | None = None,
        destination_type: str | None = None,
        raw: object = _RAW_UNSET,
        deadline: float | None = None,
    ) -> Any:
        raw = self._resolve_raw(raw)
        self._validate_non_empty_string(destination, "destination")
        attributes = self._build_destination_attributes(
            destination=destination,
            destination_type=destination_type,
        )
        attributes["types"] = self._normalize_network_diagnostic_types(types)
        if timeout is not None:
            attributes["timeout"] = timeout

        return self.enqueue_actions(
            [{"type": "getNetworkDiagnosticTask", "attributes": attributes}],
            raw=raw,
            **({"deadline": deadline, "same_endpoint": True} if deadline is not None else {}),
        )

    def enqueue_reset_network_diag_counter_task(
        self,
        *,
        types: Sequence[str | int],
        destination: str | None = None,
        timeout: int | None = None,
        destination_type: str | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        validated = self._normalize_network_diagnostic_types(types)
        non_resettable = [
            t for t in validated
            if t not in RESETTABLE_DIAGNOSTIC_TLVS
        ]
        if non_resettable:
            raise OTBRUsageError(
                f"Non-resettable TLV(s): {non_resettable!r}. "
                f"Only {sorted(RESETTABLE_DIAGNOSTIC_TLVS)!r} can be reset."
            )
        attributes: dict[str, Any] = {"types": validated}
        if destination is not None:
            attributes.update(
                self._build_destination_attributes(
                    destination=destination,
                    destination_type=destination_type,
                )
            )
        if timeout is not None:
            attributes["timeout"] = timeout

        return self.enqueue_actions(
            [{"type": "resetNetworkDiagCounterTask", "attributes": attributes}],
            raw=raw,
        )

    def enqueue_get_energy_scan_task(
        self,
        *,
        destination: str,
        channel_mask: Sequence[int],
        count: int | None = None,
        period: int | None = None,
        scan_duration: int | None = None,
        timeout: int | None = None,
        destination_type: str | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        self._validate_non_empty_string(destination, "destination")
        attributes = self._build_destination_attributes(
            destination=destination,
            destination_type=destination_type,
        )
        attributes["channelMask"] = self._validate_non_empty_sequence(
            channel_mask, "channel_mask"
        )
        if count is not None:
            attributes["count"] = count
        if period is not None:
            attributes["period"] = period
        if scan_duration is not None:
            attributes["scanDuration"] = scan_duration
        if timeout is not None:
            attributes["timeout"] = timeout

        return self.enqueue_actions(
            [{"type": "getEnergyScanTask", "attributes": attributes}],
            raw=raw,
        )

    def enqueue_update_device_collection_task(
        self,
        *,
        max_age: int,
        max_retries: int,
        device_count: int,
        timeout: int,
        raw: object = _RAW_UNSET,
    ) -> Any:
        raw = self._resolve_raw(raw)
        attributes = {
            "maxAge": max_age,
            "maxRetries": max_retries,
            "deviceCount": device_count,
            "timeout": timeout,
        }

        return self.enqueue_actions(
            [{"type": "updateDeviceCollectionTask", "attributes": attributes}],
            raw=raw,
        )

    # -----------------------------------------------------------------------
    # Action Lifecycle: Polling Helper
    # -----------------------------------------------------------------------

    def wait_for_action(
        self,
        action_id: str,
        *,
        poll_interval: float = ACTION_POLL_INTERVAL_DEFAULT,
        poll_timeout: float = ACTION_POLL_TIMEOUT_DEFAULT,
        raise_on_stopped: bool = True,
        raw: object = _RAW_UNSET,
        deadline: float | None = None,
        expected_type: str | None = None,
    ) -> Any:
        """
        Poll GET /api/actions/{action_id} until the action reaches a terminal
        status (completed, stopped, or failed), then return the action item.

        Args:
            action_id: UUID returned when the action was enqueued.
            poll_interval: Seconds between polls (default ACTION_POLL_INTERVAL_DEFAULT).
            poll_timeout: Wall-clock seconds before raising OTBRActionTimeoutError
                          (default ACTION_POLL_TIMEOUT_DEFAULT).
            raise_on_stopped: If True (default), raise OTBRActionFailedError when
                              status is 'stopped' or 'failed'.
            raw: If True, return raw JSON:API envelope; else return flattened item.

        Returns:
            The action item dict at terminal state.

        Raises:
            OTBRActionTimeoutError: poll_timeout exceeded.
            OTBRActionFailedError: Action stopped or failed (when raise_on_stopped=True).
            OTBRConnectionError, OTBRHTTPError, OTBRInvalidResponseError: propagated.
        """
        raw = expected_type is not None or self._resolve_raw(raw)
        deadline = _phase_deadline(poll_timeout, deadline)
        last_action: Any = None
        last_status = "unknown"

        while True:
            try:
                if expected_type is None:
                    action = self.get_action(action_id, raw=raw, deadline=deadline)
                else:
                    action = self.get_action(action_id, raw=True, deadline=deadline, same_endpoint=True)
            except OTBRHTTPError as exc:
                if exc.status_code == 404:
                    raise OTBRActionDisappearedError(
                        f"Action {action_id} disappeared before reaching a terminal state",
                        action_id=action_id,
                        status=last_status,
                        action=last_action,
                    ) from exc
                raise
            except OTBRConnectionError as exc:
                if time.monotonic() >= deadline:
                    raise OTBRActionTimeoutError(
                        f"Action {action_id} did not complete within {poll_timeout}s",
                        action_id=action_id,
                        status=last_status,
                        action=last_action,
                    ) from exc
                raise

            if raw:
                data_node = action.get("data") if isinstance(
                    action, dict) else None
                attrs = data_node.get("attributes", {}) if isinstance(
                    data_node, dict) else {}
                if expected_type is not None and (
                    _multicast_resource_id(data_node, expected_type) != action_id
                ):
                    raise OTBRInvalidResponseError("Polled action ID does not match the submission")
                status = attrs.get("status") if isinstance(attrs, dict) else None
            else:
                status = action.get("status") if isinstance(
                    action, dict) else None

            last_action = action
            last_status = status or "unknown"

            if status is None:
                raise OTBRInvalidResponseError(
                    f"Action {action_id} response has no 'status' field; "
                    "server response may be malformed or missing attributes"
                )

            if not isinstance(status, str) or status not in ActionStatus.ALL:
                raise OTBRInvalidResponseError(
                    f"Action {action_id} returned unknown status {status!r}: {action!r}"
                )

            if status in ActionStatus.TERMINAL and (
                expected_type is None or time.monotonic() < deadline
            ):
                if raise_on_stopped and status in (ActionStatus.STOPPED, ActionStatus.FAILED):
                    raise OTBRActionFailedError(
                        f"Action {action_id} ended with status '{status}'",
                        action_id=action_id,
                        status=status,
                        action=action,
                    )
                return action

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise OTBRActionTimeoutError(
                    f"Action {action_id} did not complete within {poll_timeout}s",
                    action_id=action_id,
                    status=status or "unknown",
                    action=action,
                )

            time.sleep(min(poll_interval, remaining))

    def run_action(
        self,
        enqueue: Callable[[], Any],
        *,
        task_timeout: int,
        poll_interval: float,
        poll_timeout: float | None = None,
        raise_on_stopped: bool = True,
        cleanup_on_timeout: bool = False,
        raw: object = _RAW_UNSET,
    ) -> Any:
        timing = ActionTimingPolicy.resolve(
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
        )
        started = time.monotonic()
        try:
            enqueued = enqueue()
        except (OTBRHTTPError, OTBRConnectionError) as exc:
            raise OTBRIndeterminateEnqueueError(
                "Action enqueue outcome is indeterminate; the request will not be replayed",
                exc,
            ) from exc
        action_id = self._extract_enqueued_action_id(enqueued)
        try:
            return self.wait_for_action(
                action_id,
                poll_interval=timing.poll_interval,
                poll_timeout=timing.poll_timeout,
                raise_on_stopped=raise_on_stopped,
                raw=raw,
            )
        except OTBRActionTimeoutError:
            if cleanup_on_timeout:
                try:
                    self.delete_action(action_id)
                except OTBRClientError as cleanup_error:
                    logging.warning(
                        "Failed to delete timed-out action %s: %s",
                        action_id,
                        cleanup_error,
                    )
            raise
        finally:
            logging.debug(
                "Action %s lifecycle elapsed=%.3fs taskTimeout=%ds pollTimeout=%.3fs",
                action_id,
                time.monotonic() - started,
                timing.task_timeout,
                timing.poll_timeout,
            )

    @staticmethod
    def _extract_enqueued_action_id(enqueued: Any) -> str:
        if not isinstance(enqueued, list) or len(enqueued) != 1:
            raise OTBRInvalidResponseError(
                "Action enqueue response must contain exactly one action"
            )
        item = enqueued[0]
        action_id = item.get("id") if isinstance(item, dict) else None
        if not isinstance(action_id, str) or not action_id.strip():
            raise OTBRInvalidResponseError(
                "Action enqueue response has no valid action ID"
            )
        return action_id

    def _multicast_server_busy(self, deadline: float | None) -> bool:
        document = self._request(
            "/api/actions", raw=True, retries=1, deadline=deadline, same_endpoint=True,
        )
        data = document.get("data") if isinstance(document, dict) else None
        if not isinstance(data, list):
            raise OTBRInvalidResponseError("Expected a JSON:API action list")
        links = document.get("links")
        # A partial page cannot establish that the diagnostics queue is idle.
        unverified = links is not None and (not isinstance(links, dict) or bool(links.get("next")))
        for item in data:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not item["type"]:
                unverified = True
                continue
            if item["type"] == ActionType.GET_NETWORK_DIAGNOSTIC:
                attrs = item.get("attributes")
                status = attrs.get("status") if isinstance(attrs, dict) else None
                if status in (ActionStatus.PENDING, ActionStatus.ACTIVE):
                    return True
                if not isinstance(status, str) or status not in ActionStatus.ALL:
                    unverified = True
        if unverified:
            raise OTBRInvalidResponseError("Cannot verify all network diagnostic action statuses")
        return False

    def resolve_multicast_options(
        self, levels: Sequence[tuple[str, Sequence[str | int]]], *,
        task_timeout: int, poll_interval: float, poll_timeout: float | None,
        max_results: int,
    ) -> tuple[list[tuple[str, list[str]]], ActionTimingPolicy]:
        if type(task_timeout) is not int or not 1 <= task_timeout <= 60:
            raise OTBRUsageError("task_timeout must be an integer from 1 to 60 seconds")
        if not math.isfinite(poll_interval) or (
            poll_timeout is not None and not math.isfinite(poll_timeout)
        ):
            raise OTBRUsageError("poll interval and timeout must be finite")
        if type(max_results) is not int or max_results < 1:
            raise OTBRUsageError("max_results must be a positive integer")
        if self.timeout <= 0:
            raise OTBRUsageError("HTTP timeout must be greater than zero")
        if not levels or len({name for name, _ in levels}) != len(levels):
            raise OTBRUsageError("Multicast levels must be nonempty and uniquely named")
        normalized = [(name, self._normalize_network_diagnostic_types(types)) for name, types in levels]
        if any(MESH_DIAGNOSTIC_TLVS.intersection(types) for _, types in normalized):
            raise OTBRUsageError("Mesh diagnostic TLVs are not supported for multicast")
        timing = ActionTimingPolicy.resolve(
            task_timeout=task_timeout, poll_interval=poll_interval, poll_timeout=poll_timeout,
        )
        if not math.isfinite(timing.poll_timeout):
            raise OTBRUsageError("Derived poll timeout must be finite")
        return normalized, timing

    def fetch_multicast_diagnostics(
        self, group: str, *, types: Sequence[str | int],
        task_timeout: int = DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        max_results: int = MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS,
        deadline: float | None = None, level: str = "custom",
    ) -> MulticastLevelResult:
        """Check contention, submit once, and read the diagnostic references of one action."""
        validate_tmf_multicast_group(group)
        levels, timing = self.resolve_multicast_options(
            [(level, types)], task_timeout=task_timeout, poll_interval=poll_interval,
            poll_timeout=poll_timeout, max_results=max_results,
        )
        result = MulticastLevelResult(level, levels[0][1])
        started = time.monotonic()
        try:
            self._collect_multicast_level(group, timing, max_results, deadline, result)
        finally:
            result.elapsed_s = time.monotonic() - started
        return result

    def _collect_multicast_level(
        self, group: str, timing: ActionTimingPolicy, max_results: int,
        deadline: float | None, result: MulticastLevelResult,
    ) -> None:
        try:
            if self._multicast_server_busy(deadline):
                result.finish("server-busy", 4, "A diagnostic action is pending or active")
                return
        except OTBRClientError as exc:
            result.finish("contention-check-failed", exit_code_for_rest_exception(exc), str(exc))
            return

        poll_deadline = _phase_deadline(timing.poll_timeout, deadline)
        if time.monotonic() >= poll_deadline:
            result.finish("contention-check-failed", 3, "Deadline expired before submission")
            return
        result.post_attempted = True
        try:
            enqueued = self.enqueue_get_network_diagnostic_task(
                destination=group, destination_type=DestinationType.IPV6, types=result.types,
                timeout=timing.task_timeout, raw=True, deadline=poll_deadline,
            )
            data = enqueued.get("data") if isinstance(enqueued, dict) else None
            if not isinstance(data, list) or len(data) != 1:
                raise OTBRInvalidResponseError("Expected exactly one submitted diagnostic action")
            action_id = _multicast_resource_id(data[0], ActionType.GET_NETWORK_DIAGNOSTIC)
        except OTBRClientError as exc:
            rejected = isinstance(exc, OTBRHTTPError) and exc.status_code == 422
            result.finish(
                "server-rejected" if rejected else "submit-indeterminate",
                exit_code_for_rest_exception(exc), str(exc),
            )
            return
        result.action_id = action_id
        try:
            result.action = self.wait_for_action(
                action_id, poll_interval=timing.poll_interval, poll_timeout=timing.poll_timeout,
                raw=True, deadline=poll_deadline, expected_type=ActionType.GET_NETWORK_DIAGNOSTIC,
            )
        except OTBRActionTimeoutError as exc:
            result.finish("poll-timeout", 5, str(exc))
            return
        except OTBRActionFailedError as exc:
            result.action = exc.action
            result.finish(f"action-{exc.status}", 4, str(exc))
            return
        except OTBRClientError as exc:
            result.finish("action-status-unverified", exit_code_for_rest_exception(exc), str(exc))
            return

        try:
            refs = extract_action_result_ids(result.action)
            if refs.kind != "many":
                raise OTBRInvalidResponseError(f"Expected a to-many result, got {refs.kind}")
        except OTBRInvalidResponseError as exc:
            result.finish("unexpected-result-shape", 5, str(exc))
            return
        result.result_ids = refs.ids
        if not refs.ids:
            result.finish("completed-empty")
            return
        self._retrieve_multicast_results(
            result, max_results, _phase_deadline(_MULTICAST_RETRIEVAL_TIMEOUT, deadline),
        )
        if not result.items:
            result.finish("results-unavailable", 5, "No usable diagnostic was retrieved")
        else:
            result.finish("partial" if result.unretrieved or result.invalid else "completed")

    def _retrieve_multicast_results(
        self, result: MulticastLevelResult, max_results: int, deadline: float,
    ) -> None:
        seen_addresses: set[str] = set()
        for index, result_id in enumerate(result.result_ids):
            if index >= max_results:
                reason = "max-results-reached"
            elif time.monotonic() >= deadline:
                reason = "retrieval-budget-exhausted"
            else:
                try:
                    document = self.get_diagnostic(
                        result_id, raw=True, deadline=deadline, same_endpoint=True,
                    )
                except OTBRHTTPError as exc:
                    reason = "result-missing" if exc.status_code == 404 else f"http-{exc.status_code}"
                except OTBRConnectionError:
                    reason = "retrieval-budget-exhausted" if time.monotonic() >= deadline else "connection-error"
                except OTBRInvalidResponseError:
                    result.invalid.append({"id": result_id, "reason": "invalid-response"})
                    continue
                else:
                    if time.monotonic() >= deadline:
                        reason = "retrieval-budget-exhausted"
                    else:
                        self._add_multicast_diagnostic(result, result_id, document, seen_addresses)
                        continue
            result.unretrieved.append({"id": result_id, "reason": reason})

    def _add_multicast_diagnostic(
        self, result: MulticastLevelResult, result_id: str, document: Any,
        seen_addresses: set[str],
    ) -> None:
        data = document.get("data") if isinstance(document, dict) else None
        try:
            if _multicast_resource_id(data, DiagnosticType.NETWORK_DIAGNOSTICS) != result_id:
                raise OTBRInvalidResponseError("Diagnostic ID does not match the action reference")
        except OTBRInvalidResponseError:
            result.invalid.append({"id": result_id, "reason": "unexpected-diagnostic-resource"})
            return
        item = self._flatten_jsonapi_item(data)
        address = _usable_ext_address(item.get(DIAG_TLV_EXT_ADDRESS))
        rloc = _parse_rloc16(item.get(DIAG_TLV_RLOC16))
        if address is None or is_placeholder_ext_address(address):
            reason = "invalid-ext-address"
        elif rloc is None or rloc == 0xFFFF:
            reason = "invalid-rloc16"
        elif address in seen_addresses:
            reason = "duplicate-identity"
        else:
            seen_addresses.add(address)
            item.update(
                id=result_id, type=DiagnosticType.NETWORK_DIAGNOSTICS, extAddress=address,
                rloc16Form="child-form" if rloc & _RLOC16_CHILD_MASK else "router-form",
            )
            if DIAG_TLV_EUI in item:
                eui = item[DIAG_TLV_EUI]
                if not isinstance(eui, str) or not re.fullmatch(r"[0-9a-fA-F]{16}", eui):
                    result.invalid.append({"id": result_id, "reason": "invalid-eui"})
                    del item[DIAG_TLV_EUI]
                    del data["attributes"][DIAG_TLV_EUI]
                else:
                    item[DIAG_TLV_EUI] = eui.lower()
            result.items.append(item)
            result.diagnostic_documents.append(document)
            return
        result.invalid.append({"id": result_id, "reason": reason})

    def fetch_multicast_diagnostics_ladder(
        self, group: str, *,
        levels: Sequence[tuple[str, Sequence[str | int]]] = MULTICAST_DIAGNOSTIC_TLV_LADDER,
        task_timeout: int = DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        max_results: int = MULTICAST_DIAGNOSTICS_DEFAULT_MAX_RESULTS,
        deadline: float | None = None,
        on_start: Callable[[str, list[str]], None] | None = None,
        on_end: Callable[[MulticastLevelResult], None] | None = None,
    ) -> list[MulticastLevelResult]:
        normalized, _ = self.resolve_multicast_options(
            levels, task_timeout=task_timeout, poll_interval=poll_interval,
            poll_timeout=poll_timeout, max_results=max_results,
        )
        results: list[MulticastLevelResult] = []
        stop = None
        for name, types in normalized:
            if stop is not None:
                result = MulticastLevelResult(name, types, reason=stop)
            else:
                if on_start is not None:
                    on_start(name, types)
                result = self.fetch_multicast_diagnostics(
                    group, level=name, types=types, task_timeout=task_timeout,
                    poll_interval=poll_interval, poll_timeout=poll_timeout,
                    max_results=max_results, deadline=deadline,
                )
                if result.stops_ladder:
                    stop = result.outcome
            results.append(result)
            if on_end is not None:
                on_end(result)
        return results

    # -----------------------------------------------------------------------
    # Device Collection Workflow Methods
    # -----------------------------------------------------------------------

    def trigger_and_wait_device_collection(
        self,
        *,
        device_count: int = DEVICE_COLLECTION_DEFAULT_DEVICE_COUNT,
        max_age: int = DEVICE_COLLECTION_DEFAULT_MAX_AGE,
        max_retries: int = DEVICE_COLLECTION_DEFAULT_MAX_RETRIES,
        task_timeout: int = DEVICE_COLLECTION_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DEVICE_COLLECTION_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        raise_on_stopped: bool = False,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Enqueue an updateDeviceCollectionTask, wait for completion, and return
        the action item.

        Does NOT return the device list itself — call list_devices() after this
        to retrieve devices. Use fetch_device_collection() for the combined
        enqueue + wait + list workflow.

        Args:
            device_count: Maximum number of devices to discover.
            max_age: Maximum age (seconds) for cached device entries.
            max_retries: Maximum retries per device.
            task_timeout: Task timeout passed to the server (seconds).
            poll_interval: Seconds between status polls.
            poll_timeout: Wall-clock seconds before OTBRActionTimeoutError.
            raise_on_stopped: If True, raise OTBRActionFailedError on stopped/failed.
            raw: Return raw action item.
        """
        raw = self._resolve_raw(raw)
        return self.run_action(
            lambda: self.enqueue_update_device_collection_task(
                max_age=max_age,
                max_retries=max_retries,
                device_count=device_count,
                timeout=task_timeout,
                raw=False,
            ),
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raise_on_stopped=raise_on_stopped,
            raw=raw,
        )

    def fetch_device_collection(
        self,
        *,
        device_count: int = DEVICE_COLLECTION_DEFAULT_DEVICE_COUNT,
        max_age: int = DEVICE_COLLECTION_DEFAULT_MAX_AGE,
        max_retries: int = DEVICE_COLLECTION_DEFAULT_MAX_RETRIES,
        task_timeout: int = DEVICE_COLLECTION_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DEVICE_COLLECTION_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        fields: Mapping[str, str | Sequence[str] | None] | None = None,
        with_meta: bool = False,
        items_only: bool = False,
        whole_action_attempts: int = 1,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Convenience workflow: enqueue updateDeviceCollectionTask → wait for
        completion → return the device list.

        Equivalent to:
            trigger_and_wait_device_collection(...)
            list_devices(fields=fields, with_meta=with_meta, raw=raw)
        """
        raw = self._resolve_raw(raw)
        if whole_action_attempts < 1:
            raise OTBRUsageError("whole_action_attempts must be at least 1")
        if not 1 <= device_count <= 255:
            raise OTBRUsageError("device_count must be between 1 and 255")
        if max_age < 0:
            raise OTBRUsageError("max_age must be non-negative")
        if not 0 <= max_retries <= 255:
            raise OTBRUsageError("max_retries must be between 0 and 255")

        workflow_started = time.monotonic()
        action: Any = None
        error: OTBRClientError | None = None
        attempts = 0
        for attempts in range(1, whole_action_attempts + 1):
            logging.info(
                "Sent updateDeviceCollectionTask action"
                " (attempt=%d/%d, deviceCount=%d, maxAge=%ds, "
                "maxRetries=%d, taskTimeout=%ds)",
                attempts,
                whole_action_attempts,
                device_count,
                max_age,
                max_retries,
                task_timeout,
            )
            try:
                action = self.trigger_and_wait_device_collection(
                    device_count=device_count,
                    max_age=max_age,
                    max_retries=max_retries,
                    task_timeout=task_timeout,
                    poll_interval=poll_interval,
                    poll_timeout=poll_timeout,
                    raise_on_stopped=False,
                    raw=False,
                )
            except (
                OTBRActionTimeoutError,
                OTBRActionDisappearedError,
                OTBRIndeterminateEnqueueError,
            ) as exc:
                error = exc
                action = getattr(exc, "action", None)
                break

            status = action.get("status") if isinstance(action, dict) else None
            if status == ActionStatus.COMPLETED:
                break
            if status not in (ActionStatus.STOPPED, ActionStatus.FAILED):
                error = OTBRInvalidResponseError(
                    f"Discovery action returned non-terminal status {status!r}"
                )
                break
            if attempts < whole_action_attempts:
                logging.warning(
                    "Discovery action %s ended with status '%s'; retrying "
                    "because whole_action_attempts=%d",
                    action.get("id", "unknown"),
                    status,
                    whole_action_attempts,
                )

        status = (
            action.get("status")
            if isinstance(action, dict)
            else (
                "indeterminate_enqueue"
                if isinstance(error, OTBRIndeterminateEnqueueError)
                else getattr(error, "status", "unknown")
            )
        )
        partial = status != ActionStatus.COMPLETED
        if partial:
            logging.warning(
                "Discovery incomplete; returning partial device collection "
                "status=%s action=%s error=%s",
                status,
                action.get("id") if isinstance(action, dict) else None,
                error,
            )

        collection = self.list_devices(fields=fields, with_meta=with_meta, raw=raw)
        if with_meta and isinstance(collection, dict) and "items" in collection:
            items = collection["items"]
            collection_meta = collection.get("meta")
        else:
            items = collection
            collection_meta = None
        if items_only:
            return items

        return {
            "items": items,
            "partial": partial,
            "status": status,
            "action": action,
            "error": (
                {"type": type(error).__name__, "message": str(error)}
                if error is not None
                else None
            ),
            "freshness": {
                "maxAge": max_age,
                "fetchedAt": datetime.now(timezone.utc).isoformat(),
                "collectionMeta": collection_meta,
                "stalePossible": partial,
            },
            "attempts": attempts,
            "elapsed": time.monotonic() - workflow_started,
            "deviceCountTarget": device_count,
        }

    # -----------------------------------------------------------------------
    # Network Diagnostics Workflow Methods
    # -----------------------------------------------------------------------

    def fetch_device_diagnostics(
        self,
        device_id: str,
        *,
        types: Sequence[str | int] = RECOMMENDED_DIAGNOSTIC_TLVS,
        destination_type: str = DestinationType.EXTENDED,
        task_timeout: int = DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        return_context: bool = False,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Enqueue getNetworkDiagnosticTask for device_id, wait for completion,
        then fetch and return the resulting diagnostic item from /api/diagnostics.

        Args:
            device_id: Device extAddress (16-char hex), the item ID from /api/devices.
            types: TLV name list. Defaults to RECOMMENDED_DIAGNOSTIC_TLVS.
            destination_type: Addressing mode. Use DestinationType.EXTENDED (default)
                              for device extAddress IDs.
            task_timeout: Server-side task timeout in seconds
                          (default DIAGNOSTICS_DEFAULT_TASK_TIMEOUT).
            poll_interval: Seconds between action status polls.
            poll_timeout: Wall-clock seconds before OTBRActionTimeoutError is raised.
            raw: If True, return raw JSON:API envelope for the diagnostic item.

        Returns:
            Flattened diagnostic item dict (or raw envelope when raw=True).

        Raises:
            OTBRActionFailedError: Action stopped or failed.
            OTBRActionTimeoutError: Polling timed out.
            OTBRHTTPError: HTTP-level error from server.
            OTBRConnectionError: Server unreachable.
        """
        raw = self._resolve_raw(raw)
        action = self.run_action(
            lambda: self.enqueue_get_network_diagnostic_task(
                destination=device_id,
                types=list(types),
                timeout=task_timeout,
                destination_type=destination_type,
                raw=False,
            ),
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raise_on_stopped=True,
        )
        action_id = action.get("id", "unknown") if isinstance(action, dict) else "unknown"

        result_id = extract_action_result_id(action)
        if not result_id:
            msg = f"Completed action {action_id} has no result relationship"
            if destination_type != DestinationType.EXTENDED:
                msg += (
                    f" for destinationType='{destination_type}' destination"
                    f" {device_id!r}; the server returned no diagnostic result"
                    " reference. Older OTBR builds may not match non-extended"
                    " destinations to diagnostic results"
                )
            raise OTBRInvalidResponseError(msg)

        diagnostic = self.get_diagnostic(result_id, raw=raw)
        if return_context:
            return {
                "item": diagnostic,
                "action": action,
                "diagnosticId": result_id,
            }
        return diagnostic

    def fetch_all_devices_diagnostics(
        self,
        device_ids: Sequence[str | Mapping[str, Any]],
        *,
        types: Sequence[str | int] = RECOMMENDED_DIAGNOSTIC_TLVS,
        destination_type: str = DestinationType.EXTENDED,
        task_timeout: int = DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        skip_on_failure: bool = True,
        child_task_timeout: int = CHILD_DIAGNOSTIC_TIMING_POLICY.task_timeout,
        child_poll_timeout: float | None = None,
        clear_diagnostics: bool = False,
        items_only: bool = False,
        fallback_types: Sequence[str | int] | None = None,
        progressive_fallback: bool = False,
        include_basic_fallback: bool = True,
        child_collection_policy: str = "legacy",
        children_fetch_fast: bool = True,
        children_fetch_detail: bool = False,
        child_retry_enabled: bool = True,
        children_expand_by_rloc: bool = False,
        multicast_coverage: MulticastCoverage | None = None,
        prior_child_rloc_owners: Mapping[int, str] | None = None,
        on_progress: Callable[[int, int, str, float, str], None] | None = None,
        on_rejected_progress: Callable[[object, float, str], None] | None = None,
        on_checkpoint: Callable[[list[Any], int, int, str, str], None] | None = None,
        on_pass_checkpoint: (
            Callable[[list[Any], int, int, str, str], None] | None
        ) = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Fetch diagnostics for a list of device IDs, one device at a time.

        Args:
            device_ids: List of device extAddress strings.
            types: TLV name list.
            destination_type: Addressing mode for all devices.
            task_timeout: Server-side task timeout per device.
            poll_interval: Seconds between polls per device action.
            poll_timeout: Wall-clock seconds per device before timeout.
            skip_on_failure: If True (default), log and skip devices that fail or
                             time out; if False, raise on first failure.
            include_basic_fallback: Include the final basic TLV retry when
                                    progressive_fallback is enabled.
            children_expand_by_rloc: After the extended-address sweep, query
                                     uncovered children from current-run parent
                                     childTable entries by RLOC16. Requires
                                     destination_type 'extended'.
            multicast_coverage: Same-run multicast replies; devices and
                                expansion targets they satisfy are not queried.
            prior_child_rloc_owners: Child RLOC16 to extAddress from the previous
                                saved sweep; a failed RLOC target whose prior
                                child was collected this run at another RLOC16
                                is recorded as relocated, not unresolved.
            raw: Return raw diagnostic envelopes.

        Returns:
            List of diagnostic items, one per successfully queried device.
            Failed devices are omitted when skip_on_failure=True.
        """
        raw = self._resolve_raw(raw)
        if child_collection_policy not in {"legacy", "mode-aware"}:
            raise OTBRUsageError(
                "child_collection_policy must be 'legacy' or 'mode-aware'"
            )
        if children_expand_by_rloc and destination_type != DestinationType.EXTENDED:
            raise OTBRUsageError(
                "children_expand_by_rloc requires destination_type "
                f"'{DestinationType.EXTENDED}'"
            )
        ActionTimingPolicy.resolve(
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
        )
        child_timing = ActionTimingPolicy.resolve(
            task_timeout=child_task_timeout,
            poll_interval=poll_interval,
            poll_timeout=child_poll_timeout,
        )
        started_at = datetime.now(timezone.utc).isoformat()
        results: list[Any] = []
        normalized_devices, device_results = _normalize_batch_devices(
            device_ids, on_rejected=on_rejected_progress
        )
        all_targets_guarded = bool(normalized_devices) and all(
            _has_unresolved_extended_iid(ml_eid_iid, destination_type)
            for _device_id, _role, _mode, ml_eid_iid in normalized_devices
        )
        cleared_diagnostics = clear_diagnostics and not all_targets_guarded

        if cleared_diagnostics:
            self.delete_all_diagnostics()

        if multicast_coverage is not None and (
            raw is True or child_collection_policy != "mode-aware"
        ):
            raise OTBRUsageError(
                "multicast_coverage requires flattened output and the mode-aware child policy"
            )
        inventory_rloc: dict[str, int | None] = {}
        if multicast_coverage is not None:
            for device in device_ids:
                if isinstance(device, Mapping) and isinstance(device.get("id"), str):
                    inventory_rloc[device["id"].lower()] = _parse_rloc16(device.get("rloc16"))

        total = len(normalized_devices)
        for idx, (device_id, role, mode, ml_eid_iid) in enumerate(
            normalized_devices, start=1
        ):
            t_start = time.monotonic()
            status = "completed"
            attempted_types: list[list[str | int]] = []
            attempt_errors: list[dict[str, Any]] = []
            legacy_mode_metadata: dict[str, Any] = {}
            try:
                covered = self._multicast_covered_device(
                    multicast_coverage, device_id, role, mode,
                    inventory_rloc.get(device_id.lower()),
                    require_child_table=children_expand_by_rloc,
                    fast=children_fetch_fast, detail=children_fetch_detail,
                )
                if covered is not None:
                    item, record = covered
                    results.append(item)
                    record["elapsed"] = time.monotonic() - t_start
                    device_results.append(record)
                    continue
                if _has_unresolved_extended_iid(ml_eid_iid, destination_type):
                    status = "skipped"
                    record = {
                        "deviceId": device_id,
                        "role": role,
                        "status": status,
                        "skipReasonCode": "unresolved_mesh_local_iid",
                        "skipReason": (
                            "Saved mlEidIid is zero; extended-address diagnostics "
                            "cannot resolve this device"
                        ),
                        "mlEidIid": ml_eid_iid,
                        "destinationType": destination_type,
                        "attempts": 0,
                        "attemptedTypes": [],
                        "successfulTypes": None,
                        "fallbackRecovered": False,
                        "retryRecovered": False,
                        "passes": [],
                        "attemptErrors": [],
                        "elapsed": time.monotonic() - t_start,
                    }
                    if mode is not None:
                        record["deviceMode"] = (
                            dict(mode) if isinstance(mode, Mapping) else mode
                        )
                    device_results.append(record)
                    logging.warning(
                        "Skipping device %s for %s diagnostics: saved mlEidIid is zero "
                        "(unresolved_mesh_local_iid)",
                        device_id,
                        destination_type,
                    )
                    continue
                if child_collection_policy == "mode-aware" and role == "child":
                    mode_classification, mode_warning = _classify_child_mode(mode)
                    if mode_classification == "unknown":
                        legacy_mode_metadata = {
                            "policy": "legacy-unknown-mode",
                            "modeClassification": mode_classification,
                            "modeWarning": mode_warning,
                            "deviceMode": (
                                dict(mode) if isinstance(mode, Mapping) else mode
                            ),
                        }
                        logging.warning(
                            "Device %s has %s mode evidence; using the legacy child diagnostic policy",
                            device_id,
                            mode_warning,
                        )
                    else:
                        pass_specs: list[tuple[str, Sequence[str | int]]] = []
                        if mode_classification == "mtd":
                            if children_fetch_fast:
                                pass_specs.append(
                                    ("fast", BASIC_DIAGNOSTIC_TLVS)
                                )
                            if children_fetch_detail:
                                pass_specs.append(
                                    ("detail", CHILD_MEDIUM_DIAGNOSTIC_TLVS)
                                )
                        else:
                            pass_specs.append(
                                ("medium", CHILD_MEDIUM_DIAGNOSTIC_TLVS)
                            )
                        if mode_classification == "mtd" and not pass_specs:
                            logging.info(
                                "Skipping MTD child %s because both diagnostic passes are disabled",
                                device_id,
                            )
                        observed_rloc: list[int] = []

                        def validate_child_context(context: Any) -> None:
                            item = context.get("item") if isinstance(context, Mapping) else None
                            view = _diagnostic_identity_view(item)
                            expected = _usable_ext_address(device_id)
                            if expected is not None and "extAddress" in view:
                                if _usable_ext_address(view["extAddress"]) != expected:
                                    raise _RlocIdentityError(
                                        f"Diagnostic response contradicts child {device_id}",
                                        "identity_changed",
                                    )
                            if "rloc16" in view:
                                rloc = _parse_rloc16(view["rloc16"])
                                if observed_rloc and rloc != observed_rloc[0]:
                                    raise _RlocIdentityError(
                                        f"Diagnostic response changed RLOC16 for child {device_id}",
                                        "rloc16_mismatch",
                                    )
                                if rloc is not None and not observed_rloc:
                                    observed_rloc.append(rloc)

                        mode_outcome = self._fetch_mode_aware_diagnostic_attempts(
                            device_id,
                            mode_classification,
                            pass_specs,
                            idx=idx,
                            total=total,
                            destination_type=destination_type,
                            task_timeout=child_task_timeout,
                            poll_timeout=child_timing.poll_timeout,
                            poll_interval=poll_interval,
                            child_retry_enabled=child_retry_enabled,
                            raw=raw,
                            results=results,
                            on_pass_checkpoint=on_pass_checkpoint,
                            validate_context=validate_child_context,
                        )
                        attempted_types = mode_outcome.attempted_types
                        attempt_errors = mode_outcome.attempt_errors
                        status = mode_outcome.status
                        if mode_outcome.context is None:
                            record = {
                                "deviceId": device_id,
                                "role": role,
                                "deviceMode": (
                                    dict(mode) if isinstance(mode, Mapping) else mode
                                ),
                                "modeClassification": mode_classification,
                                "policy": "mode-aware",
                                "status": status,
                                "attempts": len(attempted_types),
                                "attemptedTypes": attempted_types,
                                "successfulTypes": None,
                                "fallbackRecovered": False,
                                "retryRecovered": mode_outcome.retry_recovered,
                                "passes": mode_outcome.passes,
                                "attemptErrors": attempt_errors,
                                "elapsed": time.monotonic() - t_start,
                            }
                            if mode_outcome.status == "skipped":
                                record["skipReason"] = (
                                    "both MTD diagnostic passes are disabled"
                                )
                            if mode_outcome.error is not None:
                                record["error"] = _diagnostic_attempt_error(
                                    mode_outcome.error
                                )
                                if not skip_on_failure:
                                    raise mode_outcome.error
                                logging.warning(
                                    "Skipping device %s: %s",
                                    device_id,
                                    mode_outcome.error,
                                )
                            device_results.append(record)
                            continue

                        diagnostic = mode_outcome.context["item"]
                        device_results.append(
                            {
                                "deviceId": device_id,
                                "role": role,
                                "deviceMode": (
                                    dict(mode) if isinstance(mode, Mapping) else mode
                                ),
                                "modeClassification": mode_classification,
                                "policy": "mode-aware",
                                "status": status,
                                "diagnosticId": mode_outcome.context["diagnosticId"],
                                "action": mode_outcome.context["action"],
                                "attempts": len(attempted_types),
                                "attemptedTypes": attempted_types,
                                "successfulTypes": mode_outcome.selected_types,
                                "fallbackRecovered": False,
                                "retryRecovered": mode_outcome.retry_recovered,
                                "selectedPass": mode_outcome.selected_pass,
                                "passes": mode_outcome.passes,
                                "attemptErrors": attempt_errors,
                                "created": (
                                    diagnostic.get("created")
                                    if isinstance(diagnostic, dict)
                                    else None
                                ),
                                "error": (
                                    _diagnostic_attempt_error(mode_outcome.error)
                                    if mode_outcome.error is not None
                                    else None
                                ),
                                "elapsed": time.monotonic() - t_start,
                            }
                        )
                        if status == "partial":
                            logging.warning(
                                "Device %s returned partial mode-aware diagnostics",
                                device_id,
                            )
                        continue

                (
                    context,
                    attempted_types,
                    attempt_errors,
                    attempt_error,
                ) = self._fetch_diagnostic_attempts(
                    device_id,
                    role,
                    idx=idx,
                    total=total,
                    types=types,
                    fallback_types=fallback_types,
                    progressive_fallback=progressive_fallback,
                    include_basic_fallback=include_basic_fallback,
                    task_timeout=task_timeout,
                    poll_timeout=poll_timeout,
                    child_task_timeout=child_task_timeout,
                    child_poll_timeout=child_timing.poll_timeout,
                    poll_interval=poll_interval,
                    destination_type=destination_type,
                    raw=raw,
                    augment_child_table=children_expand_by_rloc,
                )
                if attempt_error is not None:
                    raise attempt_error
                if context is None:
                    raise OTBRInvalidResponseError(
                        f"No diagnostic result returned for device {device_id}"
                    )
                if len(attempted_types) > 1:
                    status = "partial"
                diagnostic = context["item"]
                results.append(diagnostic)
                device_results.append(
                    {
                        "deviceId": device_id,
                        "role": role,
                        "status": status,
                        "diagnosticId": context["diagnosticId"],
                        "action": context["action"],
                        "attempts": len(attempted_types),
                        "attemptedTypes": attempted_types,
                        "successfulTypes": attempted_types[-1],
                        "fallbackRecovered": len(attempted_types) > 1,
                        "attemptErrors": attempt_errors,
                        "created": (
                            diagnostic.get("created")
                            if isinstance(diagnostic, dict)
                            else None
                        ),
                        "elapsed": time.monotonic() - t_start,
                        **legacy_mode_metadata,
                    }
                )
            except OTBRClientError as exc:
                status = "failed"
                device_results.append(
                    {
                        "deviceId": device_id,
                        "role": role,
                        "status": status,
                        "error": {
                            "type": type(exc).__name__,
                            "message": str(exc),
                            "actionId": getattr(exc, "action_id", None),
                            "actionStatus": getattr(exc, "status", None),
                        },
                        "attempts": len(attempted_types),
                        "attemptedTypes": attempted_types,
                        "fallbackRecovered": False,
                        "attemptErrors": attempt_errors,
                        "elapsed": time.monotonic() - t_start,
                        **legacy_mode_metadata,
                    }
                )
                if not skip_on_failure:
                    raise
                logging.warning("Skipping device %s: %s", device_id, exc)
            finally:
                if on_progress is not None:
                    on_progress(idx, total, device_id, time.monotonic() - t_start, status)
                if on_checkpoint is not None:
                    on_checkpoint(results, idx, total, device_id, status)
        expansion: dict[str, Any] | None = None
        if children_expand_by_rloc:
            expansion = self._expand_children_by_rloc(
                results,
                device_results,
                types=types,
                fallback_types=fallback_types,
                progressive_fallback=progressive_fallback,
                include_basic_fallback=include_basic_fallback,
                task_timeout=task_timeout,
                poll_timeout=poll_timeout,
                child_task_timeout=child_task_timeout,
                child_poll_timeout=child_timing.poll_timeout,
                poll_interval=poll_interval,
                skip_on_failure=skip_on_failure,
                child_collection_policy=child_collection_policy,
                children_fetch_fast=children_fetch_fast,
                children_fetch_detail=children_fetch_detail,
                child_retry_enabled=child_retry_enabled,
                multicast_coverage=multicast_coverage,
                prior_child_rloc_owners=prior_child_rloc_owners,
                on_progress=on_progress,
                on_checkpoint=on_checkpoint,
                on_pass_checkpoint=on_pass_checkpoint,
                raw=raw,
            )
        if items_only:
            return results
        outcome = {
            "items": results,
            "deviceResults": device_results,
            "partial": (
                any(item["status"] != "completed" for item in device_results)
                or (expansion is not None and expansion["partial"])
            ),
            "clearedDiagnostics": cleared_diagnostics,
            "startedAt": started_at,
            "completedAt": datetime.now(timezone.utc).isoformat(),
            "inputCount": len(device_ids),
            "queriedCount": len(normalized_devices),
            "attemptedCount": sum(
                item.get("attempts", 0) > 0 for item in device_results
            ),
            "childCollectionPolicy": child_collection_policy,
            "childrenFetchFast": children_fetch_fast,
            "childrenFetchDetail": children_fetch_detail,
            "childRetryEnabled": child_retry_enabled,
            "childTaskTimeout": child_task_timeout,
            "childPollTimeout": child_timing.poll_timeout,
        }
        if expansion is not None:
            outcome["childrenExpansion"] = expansion
        return reconcile_rest_diagnostics(outcome)

    @staticmethod
    def _multicast_covered_device(
        coverage: MulticastCoverage | None, device_id: str, role: str | None,
        mode: object, inventory_rloc: int | None, *,
        require_child_table: bool, fast: bool, detail: bool,
    ) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if coverage is None or role is None:
            return None
        extra: dict[str, Any] = {}
        if role in ("router", "leader"):
            record = coverage.router_record(device_id, require_child_table=require_child_table)
        elif role == "child":
            classification, _warning = _classify_child_mode(mode)
            record = coverage.child_record(device_id, classification, fast=fast, detail=detail)
            extra = {
                "deviceMode": dict(mode) if isinstance(mode, Mapping) else mode,
                "modeClassification": classification,
                "policy": "mode-aware",
            }
        else:
            return None
        if record is None or (
            inventory_rloc is not None and _parse_rloc16(record.get(DIAG_TLV_RLOC16)) != inventory_rloc
        ):
            return None
        item = coverage.item(record)
        return item, {
            "deviceId": device_id,
            "role": role,
            **extra,
            "status": "completed",
            "coverageResult": "multicast-satisfied",
            "multicastCoverage": item["collection"],
            "diagnosticId": item["id"],
            "attempts": 0,
            "attemptedTypes": [],
            "successfulTypes": None,
            "fallbackRecovered": False,
            "attemptErrors": [],
            "created": item.get("created"),
        }

    def _expand_children_by_rloc(
        self,
        results: list[Any],
        device_results: Sequence[Mapping[str, Any]],
        *,
        types: Sequence[str | int],
        fallback_types: Sequence[str | int] | None,
        progressive_fallback: bool,
        include_basic_fallback: bool,
        task_timeout: int,
        poll_timeout: float | None,
        child_task_timeout: int,
        child_poll_timeout: float,
        poll_interval: float,
        skip_on_failure: bool,
        child_collection_policy: str,
        children_fetch_fast: bool,
        children_fetch_detail: bool,
        child_retry_enabled: bool,
        on_progress: Callable[[int, int, str, float, str], None] | None,
        on_checkpoint: Callable[[list[Any], int, int, str, str], None] | None,
        on_pass_checkpoint: (
            Callable[[list[Any], int, int, str, str], None] | None
        ),
        raw: object,
        multicast_coverage: MulticastCoverage | None = None,
        prior_child_rloc_owners: Mapping[int, str] | None = None,
    ) -> dict[str, Any]:
        targets, issues, parent_count = _derive_child_rloc_targets(
            results, device_results
        )
        multicast_targets: set[int] = set()
        if multicast_coverage is not None:
            collected = {
                _usable_ext_address(_diagnostic_identity_view(item).get("extAddress")) for item in results
            }
            for target in targets:
                if target.status is not None:
                    continue
                owner = multicast_coverage.rloc_owner(target.rloc16)
                if owner is None or owner in collected:
                    continue
                classification, _warning = _classify_child_mode(target.child_mode)
                record = multicast_coverage.child_record(
                    owner, classification, fast=children_fetch_fast, detail=children_fetch_detail,
                )
                if record is not None:
                    results.append(multicast_coverage.item(record))
                    collected.add(owner)
                    target.status = "covered"
                    target.covered_ext_address = owner
                    multicast_targets.add(target.rloc16)
        stop_reason: str | None = None
        if _base_sweep_has_unresolved_action(device_results):
            stop_reason = "unresolved_prior_action"
            issues.append(
                {
                    "code": stop_reason,
                    "message": (
                        "The base sweep reported an action that may still be "
                        "active; child RLOC expansion was not started"
                    ),
                }
            )
        queue = [target for target in targets if target.status is None]
        total = len(queue)
        logging.info(
            "Child RLOC expansion: parents=%d targets=%d queued=%d issues=%d",
            parent_count,
            len(targets),
            total,
            len(issues),
        )
        records: dict[int, dict[str, Any]] = {}
        for idx, target in enumerate(queue, start=1):
            label = f"{RLOC_EXPANSION_PROGRESS_PREFIX}{target.destination}"
            t_start = time.monotonic()
            status = "not_attempted"
            try:
                if stop_reason is not None:
                    records[target.rloc16] = self._rloc_target_record(
                        target,
                        status=status,
                        reasonCode=stop_reason,
                        attempts=0,
                        attemptedTypes=[],
                        attemptErrors=[],
                        elapsed=0.0,
                    )
                    continue
                record, error = self._collect_rloc_target(
                    target,
                    results,
                    idx=idx,
                    total=total,
                    label=label,
                    types=types,
                    fallback_types=fallback_types,
                    progressive_fallback=progressive_fallback,
                    include_basic_fallback=include_basic_fallback,
                    task_timeout=task_timeout,
                    poll_timeout=poll_timeout,
                    child_task_timeout=child_task_timeout,
                    child_poll_timeout=child_poll_timeout,
                    poll_interval=poll_interval,
                    child_collection_policy=child_collection_policy,
                    children_fetch_fast=children_fetch_fast,
                    children_fetch_detail=children_fetch_detail,
                    child_retry_enabled=child_retry_enabled,
                    on_pass_checkpoint=on_pass_checkpoint,
                    raw=raw,
                )
                record["elapsed"] = time.monotonic() - t_start
                records[target.rloc16] = record
                status = record["status"]
                if error is not None and not isinstance(
                    error, _KNOWN_TERMINAL_DIAGNOSTIC_ERRORS
                ):
                    stop_reason = "unresolved_prior_action"
                    logging.warning(
                        "Stopping child RLOC expansion after unresolved action for %s: %s",
                        target.destination,
                        error,
                    )
                if error is not None and status in {"failed", "invalid_response"}:
                    if not skip_on_failure:
                        raise error
                    logging.warning(
                        "Skipping child RLOC %s: %s", target.destination, error
                    )
            finally:
                if on_progress is not None:
                    on_progress(
                        idx, total, label, time.monotonic() - t_start, status
                    )
                if on_checkpoint is not None:
                    on_checkpoint(results, idx, total, label, status)

        if prior_child_rloc_owners:
            for target in queue:
                record = records.get(target.rloc16)
                if record is not None and record["status"] in {"failed", "invalid_response"}:
                    relocated = self._relocated_child(target, prior_child_rloc_owners, results)
                    if relocated is not None:
                        record["relocatedTo"] = relocated
                        logging.info(
                            "Child RLOC %s failed, but its prior child %s was collected at %s",
                            target.destination, relocated["extAddress"], relocated["rloc16"],
                        )

        target_results: list[dict[str, Any]] = []
        for target in targets:
            if target.status == "covered" and target.rloc16 in multicast_targets:
                item = next(
                    entry for entry in results
                    if isinstance(entry, Mapping) and entry.get("extAddress") == target.covered_ext_address
                )
                target_results.append(
                    self._rloc_target_record(
                        target,
                        status="covered",
                        reasonCode="multicast_satisfied",
                        coverageResult="multicast-satisfied",
                        multicastCoverage=item["collection"],
                        extAddress=target.covered_ext_address,
                        attempts=0,
                    )
                )
            elif target.status == "covered":
                target_results.append(
                    self._rloc_target_record(
                        target,
                        status="covered",
                        reasonCode="already_collected",
                        extAddress=target.covered_ext_address,
                        attempts=0,
                    )
                )
            elif target.status == "conflict":
                target_results.append(
                    self._rloc_target_record(
                        target,
                        status="conflict",
                        reasonCode="conflicting_evidence",
                        conflicts=list(target.conflicts),
                        attempts=0,
                    )
                )
            else:
                target_results.append(records[target.rloc16])

        return {
            "enabled": True,
            "partial": bool(issues)
            or any(
                not _expansion_target_resolved(record)
                for record in target_results
            ),
            "parentCount": parent_count,
            "targetCount": len(targets),
            "attemptedCount": sum(
                record.get("attempts", 0) > 0 for record in target_results
            ),
            "completedCount": sum(
                record["status"] == "completed" for record in target_results
            ),
            "coveredCount": sum(
                record["status"] == "covered" for record in target_results
            ),
            "relocatedCount": sum("relocatedTo" in record for record in target_results),
            "results": target_results,
            "issues": issues,
        }

    @staticmethod
    def _relocated_child(
        target: _RlocExpansionTarget,
        prior_owners: Mapping[int, str],
        results: Sequence[Any],
    ) -> dict[str, str] | None:
        """Return the prior child's new location when this run collected it elsewhere."""
        prior = prior_owners.get(target.rloc16)
        classification, _warning = _classify_child_mode(target.child_mode)
        if prior is None or classification == "unknown":
            return None
        matches = []
        for item in results:
            view = _diagnostic_identity_view(item)
            if _usable_ext_address(view.get("extAddress")) == prior:
                matches.append(view)
        if len(matches) != 1:
            return None
        rloc = _parse_rloc16(matches[0].get(DIAG_TLV_RLOC16))
        if rloc is None or rloc == target.rloc16 or not rloc & _RLOC16_CHILD_MASK:
            return None
        if _classify_child_mode(matches[0].get("mode"))[0] != classification:
            return None
        return {"extAddress": prior, "rloc16": _format_rloc16(rloc)}

    @staticmethod
    def _rloc_target_record(
        target: _RlocExpansionTarget, **fields: Any
    ) -> dict[str, Any]:
        classification, warning = _classify_child_mode(target.child_mode)
        record: dict[str, Any] = {
            "destination": target.destination,
            "destinationType": DestinationType.RLOC,
            "rloc16": _format_rloc16(target.rloc16),
            "parentExtAddress": target.parent_ext_address,
            "parentRloc16": _format_rloc16(target.parent_rloc16),
            "childId": target.child_id,
            "childMode": target.child_mode,
            "modeClassification": classification,
        }
        if warning is not None:
            record["modeWarning"] = warning
        record.update(fields)
        return record

    def _collect_rloc_target(
        self,
        target: _RlocExpansionTarget,
        results: list[Any],
        *,
        idx: int,
        total: int,
        label: str,
        types: Sequence[str | int],
        fallback_types: Sequence[str | int] | None,
        progressive_fallback: bool,
        include_basic_fallback: bool,
        task_timeout: int,
        poll_timeout: float | None,
        child_task_timeout: int,
        child_poll_timeout: float,
        poll_interval: float,
        child_collection_policy: str,
        children_fetch_fast: bool,
        children_fetch_detail: bool,
        child_retry_enabled: bool,
        on_pass_checkpoint: (
            Callable[[list[Any], int, int, str, str], None] | None
        ),
        raw: object,
    ) -> tuple[dict[str, Any], OTBRClientError | None]:
        accepted_ext: list[str] = []
        expected = _format_rloc16(target.rloc16)

        def validate(context: Any) -> None:
            item = context.get("item") if isinstance(context, Mapping) else None
            view = _diagnostic_identity_view(item)
            ext_address = _usable_ext_address(view.get("extAddress"))
            if ext_address is None:
                raise _RlocIdentityError(
                    f"RLOC diagnostic for {target.destination} has no valid extAddress",
                    "identity_missing",
                )
            if _parse_rloc16(view.get("rloc16")) != target.rloc16:
                raise _RlocIdentityError(
                    f"RLOC diagnostic for {target.destination} returned rloc16 "
                    f"{view.get('rloc16')!r}, expected {expected}",
                    "rloc16_mismatch",
                )
            if accepted_ext:
                if ext_address != accepted_ext[0]:
                    raise _RlocIdentityError(
                        f"RLOC diagnostic for {target.destination} returned "
                        f"extAddress {ext_address}, expected {accepted_ext[0]}",
                        "identity_changed",
                    )
                return
            for existing in results:
                existing_ext = _usable_ext_address(
                    _diagnostic_identity_view(existing).get("extAddress")
                )
                if existing_ext == ext_address:
                    raise _RlocIdentityError(
                        f"RLOC diagnostic for {target.destination} returned "
                        f"extAddress {ext_address}, already collected at another "
                        "address in this run",
                        "identity_conflict",
                    )
            accepted_ext.append(ext_address)

        def identity_fields(error: OTBRClientError | None) -> dict[str, Any]:
            fields: dict[str, Any] = {}
            if accepted_ext:
                fields["extAddress"] = accepted_ext[0]
            if isinstance(error, _RlocIdentityError):
                fields["reasonCode"] = error.reason_code
            return fields

        classification, mode_warning = _classify_child_mode(target.child_mode)
        if child_collection_policy == "mode-aware" and classification != "unknown":
            pass_specs: list[tuple[str, Sequence[str | int]]] = []
            if classification == "mtd":
                if children_fetch_fast:
                    pass_specs.append(("fast", BASIC_DIAGNOSTIC_TLVS))
                if children_fetch_detail:
                    pass_specs.append(("detail", CHILD_MEDIUM_DIAGNOSTIC_TLVS))
            else:
                pass_specs.append(("medium", CHILD_MEDIUM_DIAGNOSTIC_TLVS))

            def pass_checkpoint(items, index, count, _destination, pass_name):
                if on_pass_checkpoint is not None:
                    on_pass_checkpoint(items, index, count, label, pass_name)

            outcome = self._fetch_mode_aware_diagnostic_attempts(
                target.destination,
                classification,
                pass_specs,
                idx=idx,
                total=total,
                destination_type=DestinationType.RLOC,
                task_timeout=child_task_timeout,
                poll_timeout=child_poll_timeout,
                poll_interval=poll_interval,
                child_retry_enabled=child_retry_enabled,
                raw=raw,
                results=results,
                on_pass_checkpoint=pass_checkpoint,
                validate_context=validate,
            )
            status = outcome.status
            if outcome.context is None and isinstance(
                outcome.error, _RlocIdentityError
            ):
                status = "invalid_response"
            record = self._rloc_target_record(
                target,
                policy="mode-aware",
                status=status,
                attempts=len(outcome.attempted_types),
                attemptedTypes=outcome.attempted_types,
                successfulTypes=outcome.selected_types,
                retryRecovered=outcome.retry_recovered,
                selectedPass=outcome.selected_pass,
                passes=outcome.passes,
                attemptErrors=outcome.attempt_errors,
                diagnosticId=(
                    outcome.context.get("diagnosticId")
                    if outcome.context is not None
                    else None
                ),
                error=(
                    _diagnostic_attempt_error(outcome.error)
                    if outcome.error is not None
                    else None
                ),
                **identity_fields(outcome.error),
            )
            if status == "skipped":
                record["reasonCode"] = "child_passes_disabled"
                record["skipReason"] = "both MTD diagnostic passes are disabled"
            return record, outcome.error

        policy = "legacy" if child_collection_policy == "legacy" else "legacy-unknown-mode"
        if policy == "legacy-unknown-mode":
            logging.warning(
                "Child RLOC %s has %s mode evidence; using the legacy child diagnostic policy",
                target.destination,
                mode_warning,
            )
        context, attempted_types, attempt_errors, error = self._fetch_diagnostic_attempts(
            target.destination,
            "child",
            idx=idx,
            total=total,
            types=types,
            fallback_types=fallback_types,
            progressive_fallback=progressive_fallback,
            include_basic_fallback=include_basic_fallback,
            task_timeout=task_timeout,
            poll_timeout=poll_timeout,
            child_task_timeout=child_task_timeout,
            child_poll_timeout=child_poll_timeout,
            poll_interval=poll_interval,
            destination_type=DestinationType.RLOC,
            raw=raw,
            validate_context=validate,
        )
        if context is None:
            if error is None:
                error = OTBRInvalidResponseError(
                    f"No diagnostic result returned for child RLOC {target.destination}"
                )
            status = (
                "invalid_response"
                if isinstance(error, _RlocIdentityError)
                else "failed"
            )
        else:
            results.append(context["item"])
            status = "partial" if len(attempted_types) > 1 else "completed"
        record = self._rloc_target_record(
            target,
            policy=policy,
            status=status,
            attempts=len(attempted_types),
            attemptedTypes=attempted_types,
            successfulTypes=attempted_types[-1] if context is not None else None,
            fallbackRecovered=context is not None and len(attempted_types) > 1,
            attemptErrors=attempt_errors,
            diagnosticId=context.get("diagnosticId") if context is not None else None,
            error=_diagnostic_attempt_error(error) if error is not None else None,
            **identity_fields(error),
        )
        return record, error

    def _fetch_diagnostic_attempts(
        self,
        device_id: str,
        role: str | None,
        *,
        idx: int,
        total: int,
        types: Sequence[str | int],
        fallback_types: Sequence[str | int] | None,
        progressive_fallback: bool,
        include_basic_fallback: bool,
        task_timeout: int,
        poll_timeout: float | None,
        child_task_timeout: int,
        child_poll_timeout: float | None,
        poll_interval: float,
        destination_type: str,
        raw: object,
        augment_child_table: bool = False,
        validate_context: Callable[[Any], None] | None = None,
    ) -> tuple[
        Any,
        list[list[str | int]],
        list[dict[str, Any]],
        OTBRClientError | None,
    ]:
        is_child = role == "child"
        selected_task_timeout = child_task_timeout if is_child else task_timeout
        selected_poll_timeout = child_poll_timeout if is_child else poll_timeout
        primary_types = (
            CHILD_DETAILED_DIAGNOSTIC_TLVS
            if progressive_fallback and is_child
            else types
        )
        fallback_sets: list[Sequence[str | int]] = []
        if progressive_fallback:
            fallback_sets.append(
                CHILD_MEDIUM_DIAGNOSTIC_TLVS
                if is_child
                else ROUTER_MEDIUM_DIAGNOSTIC_TLVS
            )
            if include_basic_fallback:
                fallback_sets.append(BASIC_DIAGNOSTIC_TLVS)
        elif fallback_types:
            fallback_sets.append(fallback_types)
        type_sets = [primary_types, *fallback_sets]
        if augment_child_table and not is_child:
            type_sets = [_with_child_table_tlv(type_set) for type_set in type_sets]
        attempted_types: list[list[str | int]] = []
        attempt_errors: list[dict[str, Any]] = []
        context = None

        try:
            for attempt_index, attempt_types in enumerate(type_sets):
                attempted_types.append(list(attempt_types))
                logging.debug(
                    "Fetching diagnostics for device %s (%d/%d) attempt %d/%d types: %s",
                    device_id,
                    idx,
                    total,
                    attempt_index + 1,
                    len(type_sets),
                    " ".join(map(str, attempt_types)),
                )
                try:
                    candidate = self.fetch_device_diagnostics(
                        device_id,
                        types=attempt_types,
                        destination_type=destination_type,
                        task_timeout=selected_task_timeout,
                        poll_interval=poll_interval,
                        poll_timeout=selected_poll_timeout,
                        return_context=True,
                        raw=raw,
                    )
                    if validate_context is not None:
                        validate_context(candidate)
                    context = candidate
                    break
                except _RlocIdentityError as exc:
                    attempt_errors.append(_diagnostic_attempt_error(exc))
                    raise
                except (OTBRActionFailedError, OTBRInvalidResponseError) as exc:
                    attempt_errors.append(_diagnostic_attempt_error(exc))
                    if attempt_index + 1 >= len(type_sets):
                        raise
                    logging.warning(
                        "Device %s attempt %d failed or returned no result; retrying with fewer TLVs",
                        device_id,
                        attempt_index + 1,
                    )
        except OTBRClientError as exc:
            return None, attempted_types, attempt_errors, exc
        return context, attempted_types, attempt_errors, None

    def _fetch_mode_aware_diagnostic_attempts(
        self,
        device_id: str,
        mode_classification: str,
        pass_specs: Sequence[tuple[str, Sequence[str | int]]],
        *,
        idx: int,
        total: int,
        destination_type: str,
        task_timeout: int,
        poll_timeout: float | None,
        poll_interval: float,
        child_retry_enabled: bool,
        raw: object,
        results: list[Any],
        on_pass_checkpoint: (
            Callable[[list[Any], int, int, str, str], None] | None
        ),
        validate_context: Callable[[Any], None] | None = None,
    ) -> _ModeAwareDiagnosticOutcome:
        attempted_types: list[list[str | int]] = []
        attempt_errors: list[dict[str, Any]] = []
        pass_outcomes: list[dict[str, Any]] = []
        selected_context: dict[str, Any] | None = None
        selected_pass: str | None = None
        selected_types: list[str | int] | None = None
        result_index: int | None = None
        retry_recovered = False
        overall_error: OTBRClientError | None = None
        unsafe_to_continue = False

        for pass_name, requested_types in pass_specs:
            pass_started = time.monotonic()
            pass_attempt_errors: list[dict[str, Any]] = []
            pass_context: dict[str, Any] | None = None
            pass_error: OTBRClientError | None = None
            max_attempts = 2 if child_retry_enabled else 1
            pass_attempt_count = 0

            for attempt_number in range(1, max_attempts + 1):
                request_types = list(requested_types)
                attempted_types.append(request_types)
                pass_attempt_count += 1
                logging.debug(
                    "Fetching %s diagnostics for %s device %s (%d/%d), "
                    "attempt %d/%d, types: %s",
                    pass_name,
                    mode_classification,
                    device_id,
                    idx,
                    total,
                    attempt_number,
                    max_attempts,
                    " ".join(map(str, request_types)),
                )
                try:
                    candidate = self.fetch_device_diagnostics(
                        device_id,
                        types=request_types,
                        destination_type=destination_type,
                        task_timeout=task_timeout,
                        poll_interval=poll_interval,
                        poll_timeout=poll_timeout,
                        return_context=True,
                        raw=raw,
                    )
                    if validate_context is not None:
                        validate_context(candidate)
                    pass_context = candidate
                    break
                except _RlocIdentityError as exc:
                    error = _diagnostic_attempt_error(exc)
                    pass_attempt_errors.append(error)
                    attempt_errors.append(error)
                    pass_error = exc
                    break
                except (OTBRActionFailedError, OTBRInvalidResponseError) as exc:
                    error = _diagnostic_attempt_error(exc)
                    pass_attempt_errors.append(error)
                    attempt_errors.append(error)
                    pass_error = exc
                    if attempt_number < max_attempts:
                        logging.warning(
                            "Device %s %s pass attempt %d returned no usable "
                            "result; retrying the same TLVs",
                            device_id,
                            pass_name,
                            attempt_number,
                        )
                        continue
                    break
                except OTBRClientError as exc:
                    error = _diagnostic_attempt_error(exc)
                    pass_attempt_errors.append(error)
                    attempt_errors.append(error)
                    pass_error = exc
                    unsafe_to_continue = True
                    break

            pass_elapsed = time.monotonic() - pass_started
            if pass_context is not None:
                pass_error = None
                selected_context = pass_context
                selected_pass = pass_name
                selected_types = list(requested_types)
                retry_recovered = (
                    retry_recovered
                    or (pass_attempt_count > 1 and bool(pass_attempt_errors))
                )
                item = pass_context["item"]
                if result_index is None:
                    result_index = len(results)
                    results.append(item)
                else:
                    results[result_index] = item
                if pass_name == "fast" and on_pass_checkpoint is not None:
                    on_pass_checkpoint(
                        results, idx, total, device_id, pass_name
                    )

            pass_status = "completed" if pass_context is not None else "failed"
            pass_outcomes.append(
                {
                    "name": pass_name,
                    "requestedTypes": list(requested_types),
                    "status": pass_status,
                    "attempts": pass_attempt_count,
                    "retryRecovered": (
                        pass_context is not None and bool(pass_attempt_errors)
                    ),
                    "attemptErrors": pass_attempt_errors,
                    "diagnosticId": (
                        pass_context.get("diagnosticId")
                        if pass_context is not None
                        else None
                    ),
                    "action": (
                        pass_context.get("action")
                        if pass_context is not None
                        else None
                    ),
                    "elapsed": pass_elapsed,
                }
            )

            if pass_context is None:
                overall_error = pass_error
            if unsafe_to_continue:
                break

        if not pass_specs:
            status = "skipped"
        elif all(item["status"] == "completed" for item in pass_outcomes):
            status = "completed"
        elif selected_context is not None:
            status = "partial"
        else:
            status = "failed"

        return _ModeAwareDiagnosticOutcome(
            context=selected_context,
            status=status,
            attempted_types=attempted_types,
            attempt_errors=attempt_errors,
            passes=pass_outcomes,
            selected_pass=selected_pass,
            selected_types=selected_types,
            retry_recovered=retry_recovered,
            error=overall_error,
        )

    def fetch_network_diagnostics_all_devices(
        self,
        *,
        update_devices: bool = True,
        device_count: int = DIAGNOSTICS_DEFAULT_DEVICE_COUNT,
        types: Sequence[str | int] = RECOMMENDED_DIAGNOSTIC_TLVS,
        destination_type: str = DestinationType.EXTENDED,
        task_timeout: int = DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        skip_on_failure: bool = True,
        clear_diagnostics: bool = True,
        items_only: bool = False,
        child_collection_policy: str = "legacy",
        children_fetch_fast: bool = True,
        children_fetch_detail: bool = False,
        child_retry_enabled: bool = True,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Full workflow:
        1. Optionally trigger updateDeviceCollectionTask and wait for it.
        2. GET /api/devices to get the device list.
        3. For each device, enqueue getNetworkDiagnosticTask, wait, fetch result.

        Returns:
            Tuple of (devices, diagnostics):
            - devices: list of device items from /api/devices
            - diagnostics: list of diagnostic items, one per device that responded
        """
        raw = self._resolve_raw(raw)
        if update_devices:
            device_outcome = self.fetch_device_collection(
                device_count=device_count, raw=False
            )
            devices = device_outcome["items"]
        else:
            devices = self.list_devices(raw=False)
            device_outcome = {
                "items": devices,
                "partial": False,
                "status": "not-refreshed",
                "action": None,
            }

        diagnostic_outcome = self.fetch_all_devices_diagnostics(
            devices,
            types=types,
            destination_type=destination_type,
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            skip_on_failure=skip_on_failure,
            clear_diagnostics=clear_diagnostics,
            child_collection_policy=child_collection_policy,
            children_fetch_fast=children_fetch_fast,
            children_fetch_detail=children_fetch_detail,
            child_retry_enabled=child_retry_enabled,
            raw=raw,
        )

        if items_only:
            return devices, diagnostic_outcome["items"]
        return {
            "devices": device_outcome,
            "diagnostics": diagnostic_outcome,
            "partial": device_outcome["partial"] or diagnostic_outcome["partial"],
        }

    # -----------------------------------------------------------------------
    # Mesh Diagnostics Method
    # -----------------------------------------------------------------------

    def fetch_mesh_diagnostics(
        self,
        device_id: str,
        *,
        types: Sequence[str] = (
            DIAG_TLV_CHILDREN,
            DIAG_TLV_CHILD_IPV6_ADDRS,
            DIAG_TLV_ROUTER_NEIGHBORS,
        ),
        destination_type: str = DestinationType.EXTENDED,
        task_timeout: int = MESH_DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = MESH_DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Enqueue getNetworkDiagnosticTask restricted to mesh-diagnostic TLVs
        (children, childIpv6Addresses, routerNeighbors), wait for completion,
        then fetch and return the resulting diagnostic item.

        These TLVs require an additional otMeshDiag round-trip on the server and
        have higher latency than standard diagnostic TLVs.

        Args:
            device_id: Device extAddress (16-char hex), the item ID from /api/devices.
            types: Subset of {"children", "childIpv6Addresses", "routerNeighbors"}.
                   Defaults to all three. Passing any other TLV name raises OTBRUsageError.
            destination_type: Addressing mode. Defaults to DestinationType.EXTENDED.
            task_timeout: Server-side task timeout in seconds
                          (default MESH_DIAGNOSTICS_DEFAULT_TASK_TIMEOUT).
            poll_interval: Seconds between action status polls
                           (default MESH_DIAGNOSTICS_DEFAULT_POLL_INTERVAL).
            poll_timeout: Wall-clock seconds before OTBRActionTimeoutError
                          (default MESH_DIAGNOSTICS_DEFAULT_POLL_TIMEOUT).
            raw: If True, return raw JSON:API envelope.

        Returns:
            Flattened diagnostic item dict containing requested mesh-diagnostic fields
            (or raw envelope when raw=True).

        Raises:
            OTBRUsageError: Any item in types is not a mesh-diagnostic TLV.
            OTBRActionFailedError: Action stopped or failed.
            OTBRActionTimeoutError: Polling timed out.
            OTBRHTTPError, OTBRConnectionError: propagated from HTTP layer.
        """
        raw = self._resolve_raw(raw)
        invalid = [t for t in types if t not in MESH_DIAGNOSTIC_TLVS]
        if invalid:
            raise OTBRUsageError(
                f"Invalid mesh-diagnostic TLV(s): {invalid!r}. "
                f"Allowed: {sorted(MESH_DIAGNOSTIC_TLVS)!r}"
            )
        if not types:
            raise OTBRUsageError(
                "types must contain at least one mesh-diagnostic TLV")

        return self.fetch_device_diagnostics(
            device_id,
            types=list(types),
            destination_type=destination_type,
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raw=raw,
        )

    def _fetch_mesh_diagnostics_for_device(
        self,
        device_id: str,
        required_types: list[str],
        *,
        destination_type: str,
        task_timeout: int,
        poll_interval: float,
        poll_timeout: float | None,
        progressive_fallback: bool,
        items_only: bool,
    ) -> _MeshDeviceAttempt:
        started = time.monotonic()
        attempted_types: list[list[str | int]] = []
        successful_types: list[list[str | int]] = []
        attempt_errors: list[dict[str, Any]] = []
        diagnostic_ids: list[str] = []
        actions: list[Any] = []
        merged: dict[str, Any] | None = None
        responsive = False
        basic_responsive = False
        status = "failed"
        fallback_allowed = True
        split_types: list[str] = []

        attempted_types.append(required_types)
        try:
            context = self.fetch_device_diagnostics(
                device_id,
                types=required_types,
                destination_type=destination_type,
                task_timeout=task_timeout,
                poll_interval=poll_interval,
                poll_timeout=poll_timeout,
                return_context=True,
                raw=False,
            )
            merged, diagnostic_id, action = _merge_mesh_context(
                merged, context, device_id
            )
            responsive = True
            successful_types.append(required_types)
            if diagnostic_id is not None:
                diagnostic_ids.append(diagnostic_id)
            actions.append(action)
            if progressive_fallback:
                split_types = [
                    diagnostic_type
                    for diagnostic_type in required_types
                    if diagnostic_type not in merged
                ]
        except (OTBRActionFailedError, OTBRInvalidResponseError) as exc:
            attempt_errors.append(_diagnostic_attempt_error(exc))
            if progressive_fallback:
                split_types = required_types
        except OTBRClientError as exc:
            attempt_errors.append(_diagnostic_attempt_error(exc))
            fallback_allowed = False

        for diagnostic_type in split_types:
            attempt = [diagnostic_type]
            attempted_types.append(attempt)
            try:
                context = self.fetch_device_diagnostics(
                    device_id,
                    types=attempt,
                    destination_type=destination_type,
                    task_timeout=task_timeout,
                    poll_interval=poll_interval,
                    poll_timeout=poll_timeout,
                    return_context=True,
                    raw=False,
                )
                merged, diagnostic_id, action = _merge_mesh_context(
                    merged, context, device_id
                )
                responsive = True
                successful_types.append(attempt)
                if diagnostic_id is not None:
                    diagnostic_ids.append(diagnostic_id)
                actions.append(action)
            except (OTBRActionFailedError, OTBRInvalidResponseError) as exc:
                attempt_errors.append(_diagnostic_attempt_error(exc))
            except OTBRClientError as exc:
                attempt_errors.append(_diagnostic_attempt_error(exc))
                fallback_allowed = False
                break

        mesh_coverage = [
            diagnostic_type
            for diagnostic_type in required_types
            if merged is not None and diagnostic_type in merged
        ]
        if (
            fallback_allowed
            and progressive_fallback
            and len(mesh_coverage) < len(required_types)
            and not responsive
            and not items_only
        ):
            attempted_types.append(list(BASIC_DIAGNOSTIC_TLVS))
            try:
                context = self.fetch_device_diagnostics(
                    device_id,
                    types=BASIC_DIAGNOSTIC_TLVS,
                    destination_type=destination_type,
                    task_timeout=task_timeout,
                    poll_interval=poll_interval,
                    poll_timeout=poll_timeout,
                    return_context=True,
                    raw=False,
                )
                responsive = True
                basic_responsive = True
                successful_types.append(list(BASIC_DIAGNOSTIC_TLVS))
                diagnostic_id = context.get("diagnosticId")
                if isinstance(diagnostic_id, str):
                    diagnostic_ids.append(diagnostic_id)
                actions.append(context.get("action"))
            except OTBRClientError as exc:
                attempt_errors.append(_diagnostic_attempt_error(exc))

        if len(mesh_coverage) == len(required_types):
            status = "completed"
        elif mesh_coverage or responsive:
            status = "partial"

        return _MeshDeviceAttempt(
            item=merged if merged is not None and mesh_coverage else None,
            status=status,
            attempted_types=attempted_types,
            successful_types=successful_types,
            mesh_coverage=mesh_coverage,
            responsive=responsive,
            basic_responsive=basic_responsive,
            diagnostic_ids=diagnostic_ids,
            actions=actions,
            attempt_errors=attempt_errors,
            elapsed=time.monotonic() - started,
        )

    def fetch_mesh_diagnostics_all_devices(
        self,
        device_ids: Sequence[str | Mapping[str, Any]],
        *,
        types: Sequence[str] = (
            DIAG_TLV_CHILDREN,
            DIAG_TLV_CHILD_IPV6_ADDRS,
            DIAG_TLV_ROUTER_NEIGHBORS,
        ),
        destination_type: str = DestinationType.EXTENDED,
        task_timeout: int = MESH_DIAGNOSTICS_DEFAULT_TASK_TIMEOUT,
        poll_interval: float = MESH_DIAGNOSTICS_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        skip_on_failure: bool = True,
        clear_diagnostics: bool = False,
        items_only: bool = False,
        progressive_fallback: bool = False,
        on_progress: Callable[[int, int, str, float, str], None] | None = None,
        on_rejected_progress: Callable[[object, float, str], None] | None = None,
        on_checkpoint: Callable[[list[Any], int, int, str, str], None] | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Fetch mesh diagnostics for a list of device IDs, one device at a time.

        When progressive_fallback is enabled, a failed combined request is
        retried as individual mesh TLVs. Structured outcomes may issue one final
        basic diagnostic as a responsiveness check; items-only mode omits it
        because it cannot add mesh coverage.
        """
        invalid = [diagnostic_type for diagnostic_type in types if diagnostic_type not in MESH_DIAGNOSTIC_TLVS]
        if invalid or not types:
            raise OTBRUsageError(
                f"Invalid mesh-diagnostic TLV(s): {invalid!r}. "
                f"Allowed: {sorted(MESH_DIAGNOSTIC_TLVS)!r}"
            )
        if not self._resolve_raw(raw):
            started_at = datetime.now(timezone.utc).isoformat()
            results: list[Any] = []
            normalized_devices, device_results = _normalize_batch_devices(
                device_ids, on_rejected=on_rejected_progress
            )

            if clear_diagnostics:
                self.delete_all_diagnostics()

            total = len(normalized_devices)
            required_types = list(types)
            for index, (device_id, role, _mode, _ml_eid_iid) in enumerate(
                normalized_devices, start=1
            ):
                attempt = self._fetch_mesh_diagnostics_for_device(
                    device_id,
                    required_types,
                    destination_type=destination_type,
                    task_timeout=task_timeout,
                    poll_interval=poll_interval,
                    poll_timeout=poll_timeout,
                    progressive_fallback=progressive_fallback,
                    items_only=items_only,
                )
                if attempt.item is not None:
                    results.append(attempt.item)

                record: dict[str, Any] = {
                    "deviceId": device_id,
                    "role": role,
                    "status": attempt.status,
                    "attempts": len(attempt.attempted_types),
                    "attemptedTypes": attempt.attempted_types,
                    "successfulTypes": attempt.successful_types,
                    "fallbackRecovered": (
                        len(attempt.successful_types) > 0
                        and len(attempt.attempted_types) > 1
                    ),
                    "meshCoverage": attempt.mesh_coverage,
                    "responsive": attempt.responsive,
                    "basicResponsive": attempt.basic_responsive,
                    "diagnosticIds": attempt.diagnostic_ids,
                    "actions": attempt.actions,
                    "attemptErrors": attempt.attempt_errors,
                    "elapsed": attempt.elapsed,
                }
                if attempt.status == "failed" and attempt.attempt_errors:
                    record["error"] = attempt.attempt_errors[-1]
                device_results.append(record)
                if attempt.status == "failed" and not skip_on_failure:
                    raise OTBRInvalidResponseError(
                        f"No mesh diagnostic result returned for device {device_id}"
                    )
                if on_progress is not None:
                    on_progress(
                        index, total, device_id, attempt.elapsed, attempt.status
                    )
                if on_checkpoint is not None:
                    on_checkpoint(
                        results, index, total, device_id, attempt.status
                    )

            if items_only:
                return results
            return {
                "items": results,
                "deviceResults": device_results,
                "partial": any(item["status"] != "completed" for item in device_results),
                "clearedDiagnostics": clear_diagnostics,
                "startedAt": started_at,
                "completedAt": datetime.now(timezone.utc).isoformat(),
                "inputCount": len(device_ids),
                "queriedCount": len(normalized_devices),
            }
        return self.fetch_all_devices_diagnostics(
            device_ids,
            types=types,
            destination_type=destination_type,
            task_timeout=task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            skip_on_failure=skip_on_failure,
            clear_diagnostics=clear_diagnostics,
            items_only=items_only,
            on_progress=on_progress,
            on_rejected_progress=on_rejected_progress,
            on_checkpoint=on_checkpoint,
            raw=raw,
        )

    # -----------------------------------------------------------------------
    # Energy Scan Workflow Method
    # -----------------------------------------------------------------------

    def fetch_energy_scan(
        self,
        *,
        destination: str,
        channel_mask: Sequence[int],
        count: int | None = None,
        period: int | None = None,
        scan_duration: int | None = None,
        destination_type: str | None = None,
        task_timeout: int | None = None,
        poll_interval: float = ENERGY_SCAN_DEFAULT_POLL_INTERVAL,
        poll_timeout: float | None = None,
        raw: object = _RAW_UNSET,
    ) -> Any:
        """
        Enqueue getEnergyScanTask, wait for completion, and return the
        resulting energyScanReport diagnostic item.

        Args:
            destination: Target device address (hex string).
            channel_mask: List of channel numbers to scan.
            count: Number of scans per channel (server default: 1).
            period: Time between scans in ms (server default: 32).
            scan_duration: Duration per channel scan in ms (server default: 0).
            destination_type: Addressing mode (default: server auto-detects).
            task_timeout: Server-side task timeout in seconds (default: server-defined).
            poll_interval: Seconds between action status polls.
            poll_timeout: Wall-clock seconds before OTBRActionTimeoutError.
                          Defaults to the derived action timing deadline.
            raw: If True, return raw JSON:API envelope for the diagnostic item.

        Returns:
            Flattened energyScanReport diagnostic item (or raw envelope).

        Raises:
            OTBRActionFailedError: Action stopped or failed.
            OTBRActionTimeoutError: Polling timed out.
            OTBRInvalidResponseError: Completed action has no result relationship.
        """
        raw = self._resolve_raw(raw)
        resolved_task_timeout = task_timeout or DIAGNOSTICS_DEFAULT_TASK_TIMEOUT
        action = self.run_action(
            lambda: self.enqueue_get_energy_scan_task(
                destination=destination,
                channel_mask=channel_mask,
                count=count,
                period=period,
                scan_duration=scan_duration,
                timeout=resolved_task_timeout,
                destination_type=destination_type,
                raw=False,
            ),
            task_timeout=resolved_task_timeout,
            poll_interval=poll_interval,
            poll_timeout=poll_timeout,
            raise_on_stopped=True,
        )
        action_id = action.get("id", "unknown") if isinstance(action, dict) else "unknown"

        result_id = extract_action_result_id(action)
        if not result_id:
            raise OTBRInvalidResponseError(
                f"Completed energy-scan action {action_id} has no result relationship"
            )
        return self.get_diagnostic(result_id, raw=raw)

    # -----------------------------------------------------------------------
    # Node Convenience Method
    # -----------------------------------------------------------------------

    def get_node_info(self) -> dict[str, Any]:
        """
        Fetch commonly-needed node attributes from the /api/node endpoint.

        Returns a flattened dict with rloc16, extAddress, mlEidIid, role, etc.
        Equivalent to get_node() with default (flattened) output.
        """
        result = self.get_node(raw=False)
        return result if isinstance(result, dict) else {}

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        query: Mapping[str, str] | None = None,
        data: Any | None = None,
        accept: str | None = None,
        content_type: str | None = None,
        raw: bool = False,
        with_meta: bool = False,
        timeout: int | None = None,
        retries: int | None = None,
        retryable: bool | None = None,
        deadline: float | None = None,
        same_endpoint: bool = False,
        private_response: bool = False,
    ) -> Any:
        url = self._build_url(path, query)
        body = self._encode_body(data, content_type)
        request = Request(
            url=url,
            data=body,
            headers=self._build_headers(
                accept=accept, content_type=content_type),
            method=method,
        )

        logging.debug(
            "HTTP Request: method=%s, url=%s, headers=%s, body_len=%s",
            method,
            url,
            dict(request.headers),
            len(body) if body else 0,
        )
        if body:
            logging.debug(
                "HTTP Request body: %s",
                self._redact_request_body(body, content_type),
            )

        method_is_retryable = method.upper() in RETRYABLE_METHODS
        operation_is_retryable = method_is_retryable if retryable is None else retryable
        configured_attempts = retries if retries is not None else self.retries
        effective_attempts = max(1, configured_attempts) if operation_is_retryable else 1
        last_exc: Exception | None = None
        last_exc_body: bytes = b""

        for attempt in range(effective_attempts):
            last_exc_body = b""
            try:
                request_timeout = self._request_timeout(timeout, deadline)
                open_request = _open_same_endpoint if same_endpoint else urlopen
                with open_request(request, timeout=request_timeout) as response:
                    response_body = response.read()
                    media_type = self._parse_media_type(
                        response.headers.get("Content-Type")
                    )
                    
                    # Log response details for debugging
                    logging.debug(
                        "HTTP Response: status=%s, headers=%s, body_len=%s",
                        response.status,
                        "<private>" if private_response else dict(response.headers),
                        len(response_body),
                    )
                    if response_body and not private_response:
                        logging.debug(
                            "HTTP Response body: %s",
                            self._response_body_for_logging(
                                path, response_body, media_type
                            ),
                            extra={"td_file_omit": self.log_thread_secrets},
                        )

                if not response_body:
                    return None

                payload = self._decode_response_body(response_body, media_type)
                if raw:
                    return payload

                return self._normalize_response_payload(
                    payload, media_type, with_meta=with_meta
                )
            except HTTPError as exc:
                last_exc = exc
                can_retry = (
                    operation_is_retryable
                    and exc.code in RETRYABLE_STATUS_CODES
                    and attempt < effective_attempts - 1
                )
                try:
                    try:
                        if not same_endpoint:
                            last_exc_body = exc.read()
                    except _BODY_READ_ERRORS as read_error:
                        logging.warning(
                            "HTTP error body unavailable: method=%s endpoint=%s status=%s "
                            "attempt=%d/%d error_type=%s retry=%s",
                            method, path, exc.code, attempt + 1, effective_attempts,
                            type(read_error).__name__, can_retry,
                        )
                finally:
                    try:
                        exc.close()
                    except (OSError, IncompleteRead, RemoteDisconnected) as close_error:
                        logging.warning(
                            "HTTP error response close failed: method=%s endpoint=%s error_type=%s",
                            method, path, type(close_error).__name__,
                        )
                logging.debug(
                    "HTTP Error Response: status=%s, headers=%s, body_len=%s, retry=%s",
                    exc.code,
                    "<private>" if private_response else dict(exc.headers),
                    len(last_exc_body),
                    can_retry,
                )
                if last_exc_body:
                    logging.debug(
                        "HTTP Error Response body: %s",
                        self._response_body_for_logging(
                            path,
                            last_exc_body,
                            self._parse_media_type(
                                exc.headers.get("Content-Type")
                            ),
                        ),
                        extra={"td_file_omit": self.log_thread_secrets},
                    )
                if not can_retry:
                    if same_endpoint:
                        raise OTBRHTTPError(exc.code, "OTBR request failed", url) from None
                    raise self._build_http_error(exc, url, last_exc_body) from exc
                logging.warning(
                    "HTTP %d on attempt %d/%d for %s; retrying",
                    exc.code, attempt + 1, effective_attempts, url,
                )
            except (URLError, *_BODY_READ_ERRORS) as exc:
                last_exc = exc
                can_retry = operation_is_retryable and attempt < effective_attempts - 1
                logging.warning(
                    "HTTP transport failure: method=%s endpoint=%s attempt=%d/%d error_type=%s retry=%s",
                    method,
                    path,
                    attempt + 1,
                    effective_attempts,
                    type(exc).__name__,
                    can_retry,
                )
                if not can_retry:
                    break

            retry_after = (
                last_exc.headers.get("Retry-After")
                if isinstance(last_exc, HTTPError) and last_exc.headers
                else None
            )
            delay = self._retry_delay(attempt, retry_after)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                delay = min(delay, remaining)
            if delay > 0:
                time.sleep(delay)

        if isinstance(last_exc, HTTPError):
            if same_endpoint:
                raise OTBRHTTPError(last_exc.code, "OTBR request failed", url) from None
            raise self._build_http_error(last_exc, url, last_exc_body) from last_exc
        raise OTBRConnectionError(
            f"Failed to reach OTBR API at {url}: {type(last_exc).__name__}"
        ) from last_exc

    def _request_timeout(
        self, timeout: int | None, deadline: float | None
    ) -> float:
        request_timeout = float(self.timeout if timeout is None else timeout)
        if deadline is None:
            return request_timeout
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OTBRConnectionError("HTTP workflow deadline expired before request")
        return min(request_timeout, remaining)

    def _retry_delay(self, attempt: int, retry_after: str | None) -> float:
        delay = min(float(RETRY_BACKOFF_BASE ** attempt), self.retry_backoff_max)
        if retry_after:
            parsed_delay = self._parse_retry_after(retry_after)
            if parsed_delay is not None:
                delay = min(parsed_delay, self.retry_backoff_max)
        if self.retry_jitter:
            delay = min(
                delay + random.uniform(0.0, self.retry_jitter),
                self.retry_backoff_max,
            )
        return delay

    @staticmethod
    def _parse_retry_after(value: str) -> float | None:
        try:
            return max(0.0, float(value.strip()))
        except ValueError:
            try:
                retry_at = parsedate_to_datetime(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return max(0.0, (retry_at - datetime.now(timezone.utc)).total_seconds())

    def _build_http_error(
        self, exc: HTTPError, url: str, error_body: bytes
    ) -> OTBRHTTPError:
        media_type = self._parse_media_type(exc.headers.get("Content-Type"))
        body_text = error_body.decode("utf-8", errors="replace") if error_body else None
        payload = (
            self._parse_payload_from_text(body_text, media_type)
            if body_text is not None
            else None
        )
        if payload is not None:
            redacted_payload = redact_sensitive_payload(payload)
            payload = json.loads(
                redact_sensitive_text(json.dumps(redacted_payload))
            )
        if body_text is not None:
            body_text = redact_sensitive_text(body_text)
        return OTBRHTTPError(
            status_code=exc.code,
            reason=exc.reason,
            url=url,
            errors=self._parse_error_details(payload, exc.code, exc.reason),
            payload=payload,
            body=body_text,
        )

    @staticmethod
    def _redact_request_body(body: bytes, content_type: str | None) -> str:
        if content_type == "text/plain":
            return "<redacted text/plain body>"
        if content_type not in JSON_CONTENT_TYPES:
            return body.decode("utf-8", errors="replace")
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return "<unparseable JSON body>"

        return json.dumps(
            redact_sensitive_payload(payload, replacement="<redacted>"), sort_keys=True
        )

    def _build_url(self, path: str, query: Mapping[str, str] | None = None) -> str:
        url = f"{self.base_url}{path}"
        if query:
            url = f"{url}?{urlencode(query)}"
        return url

    def _build_headers(
        self, *, accept: str | None = None, content_type: str | None = None
    ) -> dict[str, str]:
        headers = {
            "Accept": accept or self.accept,
            "User-Agent": self.user_agent,
        }
        if content_type:
            headers["Content-Type"] = content_type
        return headers

    def _encode_body(self, data: Any | None, content_type: str | None) -> bytes | None:
        if data is None:
            return None
        if content_type == "text/plain":
            if not isinstance(data, str):
                raise TypeError("text/plain request bodies must be strings")
            return data.encode("utf-8")
        if content_type in JSON_CONTENT_TYPES or content_type == "application/json":
            return json.dumps(data).encode("utf-8")
        raise OTBRUsageError(
            f"Unsupported request content type: {content_type}")

    def _decode_response_body(
        self, response_body: bytes, media_type: str | None
    ) -> Any:
        body_text = response_body.decode("utf-8", errors="replace")
        payload = self._parse_payload_from_text(body_text, media_type)
        if payload is None:
            return body_text
        return payload

    def _parse_payload_from_text(
        self, body_text: str, media_type: str | None
    ) -> Any | None:
        stripped = body_text.strip()
        if not stripped:
            return None
        if media_type in JSON_CONTENT_TYPES or stripped[0] in '[{"':
            try:
                return json.loads(body_text)
            except json.JSONDecodeError as exc:
                raise OTBRInvalidResponseError(
                    f"Invalid JSON response: {exc}") from exc
        return None

    def _normalize_response_payload(
        self, payload: Any, media_type: str | None, *, with_meta: bool
    ) -> Any:
        if media_type == "application/vnd.api+json" and isinstance(payload, dict):
            return self._flatten_jsonapi_document(payload, with_meta=with_meta)
        return payload

    def _flatten_jsonapi_document(
        self, payload: Mapping[str, Any], *, with_meta: bool
    ) -> Any:
        data = payload.get("data")
        if isinstance(data, list):
            items = [self._flatten_jsonapi_item(item) for item in data]
            if with_meta:
                return {"items": items, "meta": payload.get("meta")}
            return items
        if isinstance(data, dict):
            item = self._flatten_jsonapi_item(data)
            if with_meta and "meta" in payload:
                item["_meta"] = payload["meta"]
            return item
        return dict(payload)

    def _flatten_jsonapi_item(self, item: Mapping[str, Any]) -> dict[str, Any]:
        flattened = {
            "id": item.get("id"),
            "type": item.get("type"),
        }

        attributes = item.get("attributes")
        if isinstance(attributes, dict):
            flattened.update(attributes)

        relationships = item.get("relationships")
        if relationships:
            flattened["relationships"] = relationships

        meta = item.get("meta")
        if meta:
            flattened["_meta"] = meta

        links = item.get("links")
        if links:
            flattened["_links"] = links

        return flattened

    def _parse_error_details(
        self,
        payload: Any,
        status_code: int,
        reason: str,
    ) -> list[OTBRErrorDetail]:
        if isinstance(payload, dict):
            if isinstance(payload.get("errors"), list):
                details: list[OTBRErrorDetail] = []
                for error in payload["errors"]:
                    if isinstance(error, dict):
                        details.append(
                            OTBRErrorDetail(
                                title=str(error.get("title", reason)),
                                status=self._coerce_int(error.get("status"))
                                or status_code,
                                detail=error.get("detail"),
                                links=error.get("links"),
                            )
                        )
                if details:
                    return details

            if "title" in payload or "detail" in payload:
                return [
                    OTBRErrorDetail(
                        title=str(payload.get("title", reason)),
                        status=self._coerce_int(
                            payload.get("status")) or status_code,
                        detail=payload.get("detail"),
                        links=payload.get("links"),
                    )
                ]

        return [OTBRErrorDetail(title=reason, status=status_code)]

    def _build_fields_query(
        self,
        fields: Mapping[str, str | Sequence[str] | None] | None,
    ) -> dict[str, str] | None:
        if not fields:
            return None

        query: dict[str, str] = {}
        for resource_type, value in fields.items():
            key = f"fields[{resource_type}]"
            if value is None:
                query[key] = ""
            elif isinstance(value, str):
                query[key] = value
            else:
                query[key] = ",".join(value)
        return query

    _DEST_TYPE_LENGTHS: dict[str, int] = {
        "extended": 16,
        "mleid": 16,
        "rloc": 6,
    }

    def _build_destination_attributes(
        self,
        *,
        destination: str,
        destination_type: str | None = None,
    ) -> dict[str, Any]:
        self._validate_non_empty_string(destination, "destination")
        if destination_type == DestinationType.IPV6:
            _unscoped_ipv6_address(destination)
        elif destination_type:
            if destination_type not in self._DEST_TYPE_LENGTHS:
                raise OTBRUsageError(
                    "destination_type must be one of "
                    f"{sorted((*self._DEST_TYPE_LENGTHS, DestinationType.IPV6))!r}"
                )
            expected = self._DEST_TYPE_LENGTHS[destination_type]
            if len(destination) != expected:
                raise OTBRUsageError(
                    f"destination must be {expected} hex chars for type "
                    f"'{destination_type}', got {len(destination)}"
                )
        attributes: dict[str, Any] = {"destination": destination}
        if destination_type:
            attributes["destinationType"] = destination_type
        return attributes

    def _validate_non_empty_sequence(
        self, values: Sequence[Any], field_name: str
    ) -> list[Any]:
        items = list(values)
        if not items:
            raise OTBRUsageError(
                f"{field_name} must contain at least one item")
        return items

    def _normalize_network_diagnostic_types(
        self, types: Sequence[str | int]
    ) -> list[str]:
        normalized: list[str] = []
        for diagnostic_type in self._validate_non_empty_sequence(types, "types"):
            if isinstance(diagnostic_type, int):
                wire_name = _NETWORK_DIAGNOSTIC_TYPE_IDS.get(diagnostic_type)
                if wire_name is None:
                    raise OTBRUsageError(
                        f"Unsupported network diagnostic TLV ID: {diagnostic_type}"
                    )
            elif isinstance(diagnostic_type, str):
                wire_name = _NETWORK_DIAGNOSTIC_TYPE_ALIASES.get(
                    diagnostic_type, diagnostic_type
                )
            else:
                raise OTBRUsageError(
                    "network diagnostic types must be strings or integer TLV IDs"
                )
            if wire_name not in normalized:
                normalized.append(wire_name)
        return normalized

    def _validate_non_empty_string(self, value: str, field_name: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise OTBRUsageError(f"{field_name} must be a non-empty string")
        return value

    def _parse_media_type(self, content_type: str | None) -> str | None:
        if not content_type:
            return None
        return content_type.split(";", 1)[0].strip().lower()

    def _coerce_int(self, value: Any) -> int | None:
        try:
            if value is None:
                return None
            return int(value)
        except (TypeError, ValueError):
            return None


def _phase_deadline(seconds: float, outer_deadline: float | None) -> float:
    deadline = time.monotonic() + seconds
    return min(deadline, outer_deadline) if outer_deadline is not None else deadline


def _unscoped_ipv6_address(address: str) -> ipaddress.IPv6Address:
    try:
        if isinstance(address, str) and "%" not in address:
            return ipaddress.IPv6Address(address)
    except ipaddress.AddressValueError as exc:
        raise OTBRUsageError("Destination must be an IPv6 address without a zone ID") from exc
    raise OTBRUsageError("Destination must be an IPv6 address without a zone ID")


def validate_tmf_multicast_group(address: str) -> str:
    """Validate link-local or realm-local TMF multicast addressing."""
    parsed = _unscoped_ipv6_address(address)
    octets = parsed.packed
    flags, scope = octets[1] >> 4, octets[1] & 0x0F
    prefix_based = bool(flags & 0x2)
    if (
        not parsed.is_multicast or scope not in (2, 3) or flags & 0xC
        or (prefix_based and (not flags & 0x1 or octets[2] != 0 or octets[3] > 64))
        or not any(octets[12:] if prefix_based else octets[2:])
    ):
        raise OTBRUsageError("Destination must be a valid TMF multicast group")
    return address


def normalize_multicast_mesh_local_prefix(value: object) -> str:
    try:
        return str(parse_mesh_local_network(value))
    except ValueError as exc:
        raise OTBRUsageError("Expected a valid mesh-local /64 prefix") from exc


def build_all_thread_nodes_group(mesh_local_prefix: str) -> str:
    try:
        return validate_tmf_multicast_group(all_thread_nodes_group(parse_mesh_local_network(mesh_local_prefix)))
    except ValueError as exc:
        raise OTBRUsageError("Expected a valid mesh-local /64 prefix") from exc


def _multicast_resource_id(resource: Any, resource_type: str) -> str:
    if not isinstance(resource, dict) or resource.get("type") != resource_type:
        raise OTBRInvalidResponseError(f"Expected a {resource_type} resource")
    value = resource.get("id")
    try:
        if isinstance(value, str):
            return str(UUID(value))
    except ValueError as exc:
        raise OTBRInvalidResponseError(f"Invalid {resource_type} resource ID") from exc
    raise OTBRInvalidResponseError(f"Missing {resource_type} resource ID")


def extract_action_result_ids(action: Any) -> ActionResultRefs:
    action = action.get("data", action) if isinstance(action, dict) else None
    relationships = action.get("relationships") if isinstance(action, dict) else None
    if relationships is None:
        return ActionResultRefs("absent")
    if not isinstance(relationships, dict):
        raise OTBRInvalidResponseError("Invalid action relationships")
    result = relationships.get("result")
    if result is None:
        return ActionResultRefs("absent")
    if not isinstance(result, dict):
        raise OTBRInvalidResponseError("Invalid action result relationship")
    data = result.get("data")
    if data is None:
        return ActionResultRefs("absent")
    if isinstance(data, dict):
        result_id = data.get("id")
        return ActionResultRefs("one", (result_id,) if isinstance(result_id, str) and result_id else ())
    if not isinstance(data, list):
        raise OTBRInvalidResponseError("Invalid action result linkage")
    ids = tuple(_multicast_resource_id(ref, "diagnostics") for ref in data)
    if len(set(ids)) != len(ids):
        raise OTBRInvalidResponseError("Duplicate diagnostic reference in action result")
    return ActionResultRefs("many", ids)


def merge_multicast_ladder_results(level_results: Sequence[MulticastLevelResult]) -> dict[str, Any]:
    merged: dict[str, dict[str, Any]] = {}
    observations: dict[int, dict[str, None]] = {}
    conflicts: list[dict[str, Any]] = []
    ladder: list[dict[str, Any]] = []
    for level in level_results:
        items = level.items if level.outcome in ("completed", "partial") else []
        new_responders = 0
        for item in items:
            address, result_id = item["extAddress"], item["id"]
            rloc = _parse_rloc16(item["rloc16"])
            if rloc is not None:
                observations.setdefault(rloc, {})[address] = None
            if address not in merged:
                merged[address] = {**item, "multicast": {"levels": [], "diagnosticIds": {}, "conflicts": []}}
                new_responders += 1
            row = merged[address]
            evidence = row["multicast"]
            evidence["levels"].append(level.level)
            evidence["diagnosticIds"][level.level] = result_id
            for key, reason, differs in (
                ("rloc16", "rloc16-changed", _parse_rloc16(row["rloc16"]) != rloc),
                ("eui", "eui-conflict", bool(row.get("eui") and item.get("eui") and row["eui"] != item["eui"])),
            ):
                if differs:
                    conflict = {
                        "reason": reason, "extAddress": address, "level": level.level,
                        "diagnosticId": result_id, "retained": row[key], "observed": item[key],
                    }
                    evidence["conflicts"].append(conflict)
                    conflicts.append(conflict)
            for key, value in item.items():
                if value_is_empty(row.get(key)) and not value_is_empty(value):
                    row[key] = value
        ladder.append({
            "level": level.level, "types": level.types, "actionId": level.action_id,
            "postAttempted": level.post_attempted, "outcome": level.outcome,
            "reason": level.reason, "exitCode": level.exit_code, "elapsedS": level.elapsed_s,
            "resultIds": list(level.result_ids), "resultCount": len(level.result_ids),
            "validCount": len(items), "newResponders": new_responders,
            "euiCount": sum("eui" in item for item in items),
            "unretrieved": level.unretrieved, "invalid": level.invalid,
        })
    for rloc, addresses in observations.items():
        if len(addresses) > 1:
            conflict = {"reason": "identity-conflict", "rloc16": _format_rloc16(rloc),
                        "extAddresses": list(addresses)}
            conflicts.append(conflict)
            for address in addresses:
                merged[address]["multicast"]["conflicts"].append(conflict)
    return {
        "items": list(merged.values()), "ladder": ladder, "conflicts": conflicts,
        "mergedCount": len(merged), "mergedEuiCount": sum("eui" in item for item in merged.values()),
    }


MULTICAST_HYBRID_FF03_LEVELS: tuple[tuple[str, list[str]], ...] = (
    ("A1", RECOMMENDED_DIAGNOSTIC_TLVS),
    ("A2", ROUTER_MEDIUM_DIAGNOSTIC_TLVS),
)
# CLI parity: a router reply with more than this many TLVs skips its unicast query.
MULTICAST_HYBRID_ROUTER_MIN_TLVS = 3
_MODE_FIELDS = ("fullThreadDevice", "rxOnWhenIdle", "fullNetworkData")
_TLV_FIELD_NAMES = frozenset(_NETWORK_DIAGNOSTIC_TYPE_IDS.values())


def _valid_ipv6_list(value: object) -> bool:
    if not isinstance(value, list) or not value:
        return False
    try:
        for address in value:
            if not isinstance(address, str):
                return False
            ipaddress.IPv6Address(address)
    except ValueError:
        return False
    return True


@dataclass
class MulticastCoverage:
    """Same-run multicast replies that may replace unicast diagnostic queries."""

    records: dict[str, dict[str, Any]]
    ff03_fields: dict[str, frozenset[str]]
    action_ids: dict[str, str]
    conflicted: frozenset[str]
    by_rloc: dict[int, str]

    def _record(self, ext: object, *, router: bool) -> dict[str, Any] | None:
        address = _usable_ext_address(ext)
        record = self.records.get(address) if address is not None else None
        if record is None or address in self.conflicted:
            return None
        rloc = _parse_rloc16(record.get(DIAG_TLV_RLOC16))
        if rloc is None or bool(rloc & _RLOC16_CHILD_MASK) == router:
            return None
        return record

    def router_record(self, ext: object, *, require_child_table: bool) -> dict[str, Any] | None:
        """Return a router record with enough ff03 (not ff33) TLVs, matching the CLI rule."""
        record = self._record(ext, router=True)
        if record is None:
            return None
        if len(self.ff03_fields.get(record["extAddress"], ())) <= MULTICAST_HYBRID_ROUTER_MIN_TLVS:
            return None
        if require_child_table and not isinstance(record.get(DIAG_TLV_CHILD_TABLE), list):
            return None
        return record

    def child_record(
        self, ext: object, mode_classification: str, *, fast: bool, detail: bool,
    ) -> dict[str, Any] | None:
        """Return a child record holding every field of the mode-aware pass it replaces."""
        record = self._record(ext, router=False)
        if record is None or mode_classification not in ("mtd", "ftd"):
            return None
        mode = record.get(DIAG_TLV_MODE)
        if not isinstance(mode, Mapping) or any(type(mode.get(key)) is not bool for key in _MODE_FIELDS):
            return None
        if not _valid_ipv6_list(record.get(DIAG_TLV_IPV6_ADDRESSES)):
            return None
        if mode_classification == "mtd":
            return record if fast and not detail else None
        fields = self.ff03_fields.get(record["extAddress"], frozenset())
        if DIAG_TLV_MAC_COUNTERS not in fields or not isinstance(record.get(DIAG_TLV_MAC_COUNTERS), Mapping):
            return None
        return record

    def rloc_owner(self, rloc16: int) -> str | None:
        return self.by_rloc.get(rloc16)

    def item(self, record: Mapping[str, Any]) -> dict[str, Any]:
        """Return the diagnostic item with additive collection provenance."""
        evidence = record["multicast"]
        item = {key: value for key, value in record.items() if key not in ("multicast", "rloc16Form")}
        item["collection"] = {
            "stages": list(evidence["levels"]),
            "actionIds": {level: self.action_ids[level] for level in evidence["levels"] if level in self.action_ids},
            "diagnosticIds": dict(evidence["diagnosticIds"]),
        }
        return item


def build_multicast_coverage(level_results: Sequence[MulticastLevelResult]) -> MulticastCoverage:
    """Merge ff03 (A*) and ff33 (L*) levels; only A* fields count toward router TLV coverage."""
    merged = merge_multicast_ladder_results(level_results)
    records = {item["extAddress"]: item for item in merged["items"]}
    ff03_fields: dict[str, set[str]] = {}
    for level in level_results:
        if not level.level.startswith("A") or level.outcome not in ("completed", "partial"):
            continue
        for item in level.items:
            ff03_fields.setdefault(item["extAddress"], set()).update(
                name for name in _TLV_FIELD_NAMES if item.get(name) is not None
            )
    conflicted = frozenset(
        address for address, record in records.items() if record["multicast"]["conflicts"]
    )
    owners: dict[int, set[str]] = {}
    for address, record in records.items():
        rloc = _parse_rloc16(record.get(DIAG_TLV_RLOC16))
        if rloc is not None:
            owners.setdefault(rloc, set()).add(address)
    return MulticastCoverage(
        records=records,
        ff03_fields={address: frozenset(names) for address, names in ff03_fields.items()},
        action_ids={level.level: level.action_id for level in level_results if level.action_id},
        conflicted=conflicted,
        by_rloc={
            rloc: next(iter(addresses)) for rloc, addresses in owners.items()
            if len(addresses) == 1 and not addresses & conflicted
        },
    )


def build_prior_child_rloc_owners(payload: object) -> dict[int, str]:
    """Map unique child RLOC16 values to extAddress from a saved fetch-all payload."""
    items = payload.get("items") if isinstance(payload, Mapping) else payload
    owners: dict[int, set[str]] = {}
    for item in items if isinstance(items, list) else []:
        view = _diagnostic_identity_view(item)
        address = _usable_ext_address(view.get("extAddress"))
        rloc = _parse_rloc16(view.get(DIAG_TLV_RLOC16))
        if address is not None and rloc is not None and rloc & _RLOC16_CHILD_MASK:
            owners.setdefault(rloc, set()).add(address)
    return {rloc: next(iter(addresses)) for rloc, addresses in owners.items() if len(addresses) == 1}


def extract_action_result_id(action: Any) -> str | None:
    """
    Extract the result item ID from a completed action item (flattened or raw).

    Works with both flattened items (where relationships is preserved as a dict)
    and raw JSON:API items (where the envelope structure is intact).

    Returns the result UUID string, or None if not present.
    """
    if not isinstance(action, dict):
        return None

    # Flattened form: action["relationships"]["result"]["data"]["id"]
    relationships = action.get("relationships")
    if isinstance(relationships, dict):
        result = relationships.get("result")
        if isinstance(result, dict):
            data = result.get("data")
            if isinstance(data, dict):
                result_id = data.get("id")
                # Treat empty string as absent: server bug (non-ext destinationType)
                # causes FillDiagnosticCollection() to discard the result and leave id="".
                if result_id:
                    return result_id

    # Raw JSON:API form: action["data"]["relationships"]["result"]["data"]["id"]
    data_node = action.get("data")
    if isinstance(data_node, dict):
        raw_relationships = data_node.get("relationships")
        if isinstance(raw_relationships, dict):
            result = raw_relationships.get("result")
            if isinstance(result, dict):
                inner_data = result.get("data")
                if isinstance(inner_data, dict):
                    # Treat empty string as absent (same server bug guard as above).
                    return inner_data.get("id") or None

    return None


def build_fields_mapping(items: Iterable[str] | None) -> dict[str, str] | None:
    """Convert CLI field selectors like 'threadDevice=hostname,role' into query mappings."""
    if not items:
        return None

    fields: dict[str, str] = {}
    for item in items:
        if "=" in item:
            resource_type, value = item.split("=", 1)
            fields[resource_type] = value
        else:
            fields[item] = ""
    return fields


def error_to_dict(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, OTBRHTTPError):
        return {
            "error": {
                "type": "http",
                "status": exc.status_code,
                "reason": exc.reason,
                "url": exc.url,
                "details": [detail.__dict__ for detail in exc.errors],
            }
        }
    if isinstance(exc, OTBRUsageError):
        return {"error": {"type": "usage", "message": str(exc)}}
    if isinstance(exc, OTBRConnectionError):
        return {"error": {"type": "connection", "message": str(exc)}}
    if isinstance(exc, OTBRInvalidResponseError):
        return {"error": {"type": "invalid-response", "message": str(exc)}}
    if isinstance(exc, OTBRActionTimeoutError):
        return {
            "error": {
                "type": "action-timeout",
                "action_id": exc.action_id,
                "status": exc.status,
                "message": str(exc),
            }
        }
    if isinstance(exc, OTBRActionFailedError):
        return {
            "error": {
                "type": "action-failed",
                "action_id": exc.action_id,
                "status": exc.status,
                "message": str(exc),
            }
        }
    if isinstance(exc, OTBRActionError):
        return {
            "error": {
                "type": "action-error",
                "action_id": exc.action_id,
                "status": exc.status,
                "message": str(exc),
            }
        }
    if isinstance(exc, OTBRClientError):
        return {"error": {"type": "client", "message": str(exc)}}
    return {"error": {"type": "unexpected", "message": str(exc)}}


# ---------------------------------------------------------------------------
# CLI Helper Functions
# ---------------------------------------------------------------------------

def add_common_rest_client_args(parser) -> None:
    """Add common OTBR REST API client arguments to an ArgumentParser.
    
    Adds the following standard arguments:
    - --host: OTBR REST API host (default: OT_REST_LISTEN_ADDR env or 127.0.0.1)
    - --port: OTBR REST API port (default: OT_REST_LISTEN_PORT env or 8081)
    - --base-url: Override host/port with full base URL
    - --timeout: HTTP timeout in seconds (default: 10)
    - --accept: Accept header (default: application/vnd.api+json)
    - --datadir: Data directory for output files (optional)
    
    Args:
        parser: argparse.ArgumentParser or subparser to augment
    
    Usage Example:
        >>> import argparse
        >>> from otbr_restapi_util import add_common_rest_client_args
        >>> parser = argparse.ArgumentParser()
        >>> add_common_rest_client_args(parser)
        >>> args = parser.parse_args(['--host', '192.168.1.1', '--port', '8080'])
        >>> args.host
        '192.168.1.1'
        >>> args.port
        8080
    
    Notes:
        - The --base-url argument takes precedence over --host and --port when constructing the client
        - When --host/--port are omitted, OT_REST_LISTEN_ADDR and OT_REST_LISTEN_PORT
          are used if present in the environment
        - --accept defaults to JSON:API format but can be overridden
        - --datadir is optional and typically used for output file resolution
    """
    from td_const import TD_DATA_DIR_ARG_HELP
    default_host = resolve_default_rest_host()
    default_port = resolve_default_rest_port()
    
    parser.add_argument(
        "--host",
        default=default_host,
        help=(
            f"OTBR REST API host (default: {default_host}; "
            f"falls back to {DEFAULT_HOST} when {OT_REST_LISTEN_ADDR_ENV} is unset)"
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=default_port,
        help=(
            f"OTBR REST API port (default: {default_port}; "
            f"falls back to {DEFAULT_PORT} when {OT_REST_LISTEN_PORT_ENV} is unset/invalid)"
        ),
    )
    parser.add_argument(
        "--base-url", "--url",
        help="Override host/port with a full base URL (e.g., http://10.0.0.1:8081)",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f"HTTP timeout in seconds (default: {DEFAULT_TIMEOUT})",
    )
    parser.add_argument(
        "--accept",
        default=DEFAULT_ACCEPT,
        help=f"Accept header for HTTP requests (default: {DEFAULT_ACCEPT})",
    )
    parser.add_argument(
        "--datadir",
        default=None,
        help=TD_DATA_DIR_ARG_HELP,
    )
    parser.add_argument(
        "--log-thread-secrets",
        action="store_true",
        default=False,
        help=(
            "Show Thread Network Key and PSKc in OTBR REST DEBUG response-body logs"
        ),
    )


def build_rest_client_from_args(args, **kwargs) -> OTBRRestApiClient:
    """Construct OTBRRestApiClient from parsed CLI arguments.
    
    Builds a client instance using standard arguments added by add_common_rest_client_args().
    Handles precedence: --base-url overrides --host and --port if provided.
    
    Args:
        args: argparse.Namespace with host, port, base_url, timeout, accept attributes
        **kwargs: Additional keyword arguments to pass to OTBRRestApiClient constructor
                  (e.g., retries, user_agent, default_raw)
    
    Returns:
        Configured OTBRRestApiClient instance ready for API calls
    
    Usage Example:
        >>> import argparse
        >>> from otbr_restapi_util import add_common_rest_client_args, build_rest_client_from_args
        >>> parser = argparse.ArgumentParser()
        >>> add_common_rest_client_args(parser)
        >>> args = parser.parse_args(['--host', '192.168.1.1'])
        >>> client = build_rest_client_from_args(args)
        >>> client.base_url
        'http://192.168.1.1:8081'
    
    Notes:
        - If args.base_url is provided, it takes precedence over host/port
        - Additional kwargs are forwarded to the OTBRRestApiClient constructor
        - Default values come from OT_REST_LISTEN_ADDR / OT_REST_LISTEN_PORT when set,
          otherwise from the DEFAULT_* constants in otbr_restapi_util
    
    Raises:
        AttributeError: If required arguments (host, port, timeout, accept) are missing from args
    """
    # Extract standard client parameters from args
    client_params = {
        "host": args.host,
        "port": args.port,
        "base_url": args.base_url,
        "timeout": args.timeout,
        "accept": args.accept,
        "log_thread_secrets": getattr(args, "log_thread_secrets", False),
    }
    
    # Merge with any additional kwargs
    client_params.update(kwargs)
    
    return OTBRRestApiClient(**client_params)


# ---------------------------------------------------------------------------
# Output and Exit Code Helpers
# ---------------------------------------------------------------------------

def emit_rest_payload_output(
    payload: Any,
    output_path: str | Path | None,
    logger = None,
    *,
    raw: bool = False,
    on_write: Callable[[bool], None] | None = None,
) -> None:
    """Save REST API payload to JSON file and log the operation.
    
    Centralizes the common pattern of saving JSON data and logging success/failure.
    Used by REST API CLI and download modules to standardize output handling.
    
    Args:
        payload: Data to serialize as JSON (dict, list, or JSON-serializable object)
        output_path: Path to output file, or None to skip file write
        logger: Optional logger instance for info/debug logging (uses root logger if None)
    
    Usage Example:
        >>> import logging
        >>> from pathlib import Path
        >>> from otbr_restapi_util import emit_rest_payload_output
        >>> 
        >>> data = {"devices": [{"id": "abc123", "rloc16": "0x8001"}]}
        >>> output_file = Path("/tmp/devices.json")
        >>> logger = logging.getLogger(__name__)
        >>> 
        >>> emit_rest_payload_output(data, output_file, logger)
        # Saves JSON to /tmp/devices.json and logs success
    
    Raises:
        OSError: If file write fails (logged as error before raising)
        TypeError: If payload is not JSON-serializable
    
    Notes:
        - Uses save_json_atomic() for safe atomic writes
        - Logs info message with file path on success
        - Logs debug message with JSON content for troubleshooting
        - Does nothing if output_path is None
    """
    from util_data import CollectionWriteOutcome, save_final_json
    from td_json_key_normalizer import convert_keys_to_camel_case
    
    if output_path is None:
        return
    
    if logger is None:
        import logging
        logger = logging.getLogger(__name__)
    
    output_file = Path(output_path)
    
    payload_to_save = payload if raw else convert_keys_to_camel_case(payload)

    outcome = (
        CollectionWriteOutcome.partial(
            has_usable_data=bool(
                payload_to_save.get("items") or payload_to_save.get("records")
            )
        )
        if isinstance(payload_to_save, dict) and payload_to_save.get("partial")
        else CollectionWriteOutcome.complete()
    )
    try:
        written = save_final_json(payload_to_save, output_file, outcome)
        if on_write is not None:
            on_write(written)
        if not written:
            return
        logger.info("Saved: %s", output_file)
        logger.debug(
            "Saved data into %s as JSON:\n%s",
            output_file,
            json.dumps(payload_to_save, indent=4),
        )
    except OSError as exc:
        logger.error("File write error for %s: %s", output_file, exc)
        raise


def collection_outcome_path(output_path: str | Path) -> Path:
    output = Path(output_path)
    return output.with_name(f"{output.stem}.outcome{output.suffix}")


def write_rest_collection_outcome(
    outcome: dict[str, Any],
    outcome_path: str | Path,
    *,
    raw: bool,
    command_name: str,
) -> None:
    from td_json_key_normalizer import convert_keys_to_camel_case
    from td_network_identity import resolve_network_scope
    from util_data import TD_EXT_PAN_ID_ENV_VAR, save_json_atomic, write_network_scope

    outcome_file = Path(outcome_path)
    payload = outcome if raw else convert_keys_to_camel_case(outcome)
    try:
        save_json_atomic(payload, outcome_file)
        write_network_scope(
            outcome_file,
            resolve_network_scope(outcome_file, payload, os.environ.get(TD_EXT_PAN_ID_ENV_VAR)),
        )
    except (OSError, TypeError, ValueError) as exc:
        logging.error(
            "event=diagnostic_outcome_write_failed command=%s outcome_file=%s error_type=%s error=%s",
            command_name, outcome_file, type(exc).__name__, exc,
        )
        raise
    logging.info(
        "event=diagnostic_outcome_write command=%s outcome_file=%s",
        command_name, outcome_file,
    )


def emit_rest_command_output(
    payload: Any,
    output_path: str | Path | None,
    *,
    plain_text: bool = False,
    logger=None,
    raw: bool = False,
    on_write: Callable[[bool], None] | None = None,
) -> Any:
    """Persist a command result when an output path is resolved, then return it."""
    if output_path is None:
        return payload

    if not plain_text:
        if raw and on_write is None:
            emit_rest_payload_output(payload, output_path, logger, raw=True)
        elif raw:
            emit_rest_payload_output(payload, output_path, logger, raw=True, on_write=on_write)
        else:
            if on_write is None:
                emit_rest_payload_output(payload, output_path, logger)
            else:
                emit_rest_payload_output(payload, output_path, logger, on_write=on_write)
        return payload

    from util_data import save_text_atomic

    if payload is None:
        rendered = ""
    elif isinstance(payload, str):
        rendered = payload
    else:
        rendered = json.dumps(payload, indent=4, sort_keys=True)
    if rendered and not rendered.endswith("\n"):
        rendered += "\n"

    output_file = Path(output_path)
    save_text_atomic(rendered, output_file)
    if on_write is not None:
        on_write(True)
    if logger is None:
        import logging
        logger = logging.getLogger(__name__)
    logger.info("Saved: %s", output_file)
    return payload


def rest_payload_record_count(
    payload: Any, *, single: bool = False
) -> int | Literal["unavailable"]:
    """Count only populations established by the payload or command schema."""
    if isinstance(payload, list):
        return len(payload)
    if isinstance(payload, dict):
        for key in ("items", "data"):
            if isinstance(payload.get(key), list):
                return len(payload[key])
        if (single and isinstance(payload.get("data"), dict)
                and any(key in payload["data"] for key in ("id", "type", "attributes"))):
            return 1
        if single and payload and not any(
            key in payload for key in ("items", "data", "meta", "metadata", "links", "error", "errors")
        ):
            return 1
    return "unavailable"


def emit_rest_observed_output(
    payload: Any,
    output_path: str | Path | None,
    *,
    command: str,
    stage: str,
    raw: bool = False,
    plain_text: bool = False,
    single: bool = False,
    logger=None,
    emitter: Callable[..., Any] | None = None,
) -> Any:
    """Emit the existing output and report its final publication disposition."""
    from td_logging import log_event

    written: bool | None = None
    returned = False

    def on_write(value: bool) -> None:
        nonlocal written
        written = value

    try:
        result = (emitter or emit_rest_command_output)(
            payload, output_path, plain_text=plain_text, logger=logger,
            raw=raw, on_write=on_write,
        )
        returned = True
        return result
    finally:
        disposition = (
            "failed" if not returned else
            "not_requested" if output_path is None else
            "saved" if written is True else
            "retained_previous" if written is False else "unavailable"
        )
        log_event(
            "write", source="otbr-restapi", command=command, stage=stage,
            output=str(output_path) if output_path is not None else "unavailable",
            records=rest_payload_record_count(payload, single=single),
            disposition=disposition,
        )


def exit_code_for_rest_exception(exc: Exception) -> int:
    """Map REST API exceptions to CLI exit codes.
    
    Provides standardized exit code mapping for OTBR REST API exceptions.
    Used by CLI modules to ensure consistent exit behavior across tools.
    
    Args:
        exc: Exception to map to exit code
    
    Returns:
        Integer exit code:
        - 0: Not an error (should not be called with success)
        - 1: Unexpected error or generic OTBRClientError
        - 3: Connection error (network/connectivity issues)
        - 4: HTTP error or Action error (server returned error response)
        - 5: Invalid response (malformed JSON or unexpected structure)
    
    Usage Example:
        >>> from otbr_restapi_util import OTBRConnectionError, exit_code_for_rest_exception
        >>> 
        >>> try:
        ...     # ... REST API operation ...
        ...     pass
        ... except OTBRConnectionError as exc:
        ...     exit_code = exit_code_for_rest_exception(exc)
        ...     print(f"Exiting with code {exit_code}")
        ...     sys.exit(exit_code)
        # Output: Exiting with code 3
    
    Notes:
        - Matches exit code constants from otbr_restapi_cli (EXIT_*)
        - More specific exception types take precedence
        - Falls back to exit code 1 for unexpected exceptions
        - Action errors (OTBRActionError) map to HTTP error code 4
    """
    # Connection issues
    if isinstance(exc, OTBRConnectionError):
        return 3  # EXIT_CONNECTION
    
    # HTTP and Action errors
    if isinstance(exc, (OTBRHTTPError, OTBRActionError)):
        return 4  # EXIT_HTTP
    
    # Invalid response structure
    if isinstance(exc, OTBRInvalidResponseError):
        return 5  # EXIT_INVALID_RESPONSE
    
    # Generic client error or unexpected exception
    if isinstance(exc, OTBRClientError):
        return 1  # EXIT_UNEXPECTED
    
    # Fallback for non-OTBR exceptions
    return 1  # EXIT_UNEXPECTED
