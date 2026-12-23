import asyncio
import dataclasses
import datetime
import email.utils
import errno
import json
import math
import mimetypes
import os
import argparse
import logging
import sqlite3
import sys
import time
import uuid
import unicodedata
from pathlib import Path
from typing import Sequence
from collections.abc import Awaitable, Callable
from contextlib import nullcontext

import aiohttp.web

from td_health_manifest import HealthManifestError, load_health_manifest
from td_dataset_catalog import load_dataset_catalog


def _report_catalog_error(exc: HealthManifestError) -> None:
    print(f"Error: {exc}\nCheck the dataset catalog JSON syntax and configuration.", file=sys.stderr)


if __name__ == "__main__":
    try:
        load_dataset_catalog()
    except HealthManifestError as exc:
        _report_catalog_error(exc)
        raise SystemExit(1) from None


from td_health_read import (
    DEFAULT_PAGE_SIZE,
    DEFAULT_TABLE_PAGE_SIZE,
    MAX_PAGE_SIZE,
    HealthBusyError,
    HealthCorruptStoreError,
    HealthEndpointUnavailableError,
    HealthUnavailableError,
    TDHealthReadService,
)
from td_health_observation_store import HOBAT_DATABASE_FILENAME, HealthStoreFutureSchemaError
from td_device_actions import (
    ACTION_OTBR_RESET,
    DeviceActionError,
    DeviceActionRequest,
    build_cli_args as build_device_action_cli_args,
    normalize_action_result,
    parse_device_action_request,
    record_device_ids,
    validate_request_against_record,
)
from td_source_capabilities import SourceCapabilityService
from thread_watch_cache import (
    THREAD_WATCH_SCOPE_FILENAME,
    ThreadWatchCacheError,
    ThreadWatchVerifiedPair,
    read_thread_watch_pair,
)
from td_scheduler import (
    ENABLED_ENV as TD_SCHEDULER_ENABLED_ENV_NAME,
    Scheduler,
    SchedulerSettings,
    SchedulerStateError,
)
from td_scheduler_lock import SchedulerLockError
from td_unified_dataset import UnifiedDatasetError, read_generation, read_generation_artifact
from td_logging import (
    ROUTINE_LOG_NAMES,
    SERVER_LOG_NAME,
    configure_logging,
    file_logging_enabled,
    redact_command_args,
    redact_sensitive_output,
    redact_sensitive_text,
    routine_file_logging,
)

from util_subprocess import close_subprocess_pipes, signal_subprocess
from util_data import (
    TDDataDirResolution,
    create_checkpoint_filename,
    data_file_path,
    format_data_dir_log_message,
    resolve_data_dir_with_source,
)
from td_const import (
    EVE_TOPOLOGY_FILENAME,
    EXTADDR_DEVICE_LABEL_MAP_FILENAME,
    HA_MATTER_WS_COLLECTION_OUTCOME_FILENAME,
    HA_MATTER_WS_DASHBOARD_FILENAME,
    HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME,
    HA_MATTER_WS_DIAGNOSTICS_FETCH_ALL_FILENAME,
    HA_MATTER_WS_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME,
    HA_MATTER_WS_NETWORK_TOPOLOGY_FILENAME,
    HA_MATTER_WS_SERVER_INFO_FILENAME,
    HA_MATTER_WS_THREAD_BORDER_ROUTERS_FILENAME,
    HA_MATTER_WS_TOPOLOGY_FILENAME,
    MDNS_SCOPES_BR_FILENAME,
    MDNS_SCOPES_HAP_FILENAME,
    MDNS_SCOPES_MATTER_FILENAME,
    MDNS_SCOPES_THREAD_FILENAME,
    MERGED_TOPOLOGY_ALL_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_CHILDIP6_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME,
    OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
    OTBR_CLI_ROUTER_TABLE_FILENAME,
    OTBR_CLI_THREAD_NETWORK_INFO_FILENAME,
    OTBR_RESTAPI_ACTIONS_LIST_FILENAME,
    OTBR_RESTAPI_DATASET_ACTIVE_FILENAME,
    OTBR_RESTAPI_DEVICES_FETCH_FILENAME,
    OTBR_RESTAPI_DEVICES_FILENAME,
    OTBR_RESTAPI_DEVICES_LIST_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME,
    OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME,
    TD_DATA_DIR_ARG_HELP,
    THREAD_TOOLS_DIAGNOSTICS_FILENAME,
    THREAD_WATCH_DEVICES_FILENAME,
)
from device_label import (
    normalize_valid_eui,
    ExtaddrNotFoundError,
    normalize_valid_device_label,
    normalize_valid_extaddr,
    read_device_label,
    validate_device_label_comment,
)
from td_device_label_maintenance import (
    SAVE_LABEL_LIMIT, SAVE_LABEL_RESULT_LIMIT, validate_save_request,
)
from td_device_label_sources import strict_json as _label_json

TD_WEB_HOST_ADDR = ""
TD_WEB_HOST_PORT = 9165

TD_DATA_DIR_APP_KEY = aiohttp.web.AppKey("td_data_dir", Path)
TD_SOURCE_CAPABILITIES_APP_KEY = aiohttp.web.AppKey(
    "td_source_capabilities", SourceCapabilityService
)
TD_CATALOG_APP_KEY = aiohttp.web.AppKey("td_catalog", dict)
_CLEANUP_TASK_APP_KEY = aiohttp.web.AppKey("cleanup_task", asyncio.Task)
TD_DEVICE_ACTIONS_ENABLED_APP_KEY = aiohttp.web.AppKey(
    "td_device_actions_enabled", bool
)
TD_DEVICE_RESET_ENABLED_APP_KEY = aiohttp.web.AppKey(
    "td_device_reset_enabled", bool
)
TD_LOG_THREAD_SECRETS_APP_KEY = aiohttp.web.AppKey("log_thread_secrets", bool)
TD_SCHEDULER_APP_KEY = aiohttp.web.AppKey("td_scheduler", Scheduler)

# Default max-age for data files in seconds; can be overridden per-file in FILE_ACTION_MAP.
TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT_DEV = 3600  # 1 hour in seconds
TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT_OPS = 86400  # 1 day in seconds

TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT = 86400  # 1 day in seconds
TD_FILE_CACHE_MAX_AGE_ENV_NAME = "TD_FILE_CACHE_MAX_AGE"
TD_ACTION_COST_FACTOR_ENV_NAME = "TD_ACTION_COST_FACTOR"
TD_ACTION_COST_FACTOR_DEFAULT = 1.5
TD_ACTION_COST_FACTOR = TD_ACTION_COST_FACTOR_DEFAULT
TD_DEVICE_ACTIONS_ENABLED_ENV_NAME = "TD_DEVICE_ACTIONS_ENABLED"
TD_DEVICE_RESET_ENABLED_ENV_NAME = "TD_DEVICE_RESET_ENABLED"
_TRUE_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_ENV_VALUES = frozenset({"0", "false", "no", "off"})

# ---------------------------------------------------------------------------
# Mapping table and cache helpers
# ---------------------------------------------------------------------------

_THREAD_WATCH_CANONICAL_FILENAMES = {
    name.lower(): name
    for name in (THREAD_WATCH_DEVICES_FILENAME, THREAD_WATCH_SCOPE_FILENAME)
}


@dataclasses.dataclass
class FileAction:
    """Describes how to obtain (or verify) a data file and its cache policy."""

    max_age_s: int
    # "STATIC" means the file is managed externally; never regenerated by the server.
    # A list of strings is passed as CLI arguments to td_cli.py.
    action: "str | list[str]"
    action_cost_s: int
    # When True the action is always dispatched via 202 + polling regardless of
    # action_cost_s.  Use this for any action whose worst-case duration exceeds
    # the browser-safe synchronous limit (~30 s) but is under _LONG_COST_THRESHOLD_S.
    force_async: bool = False
    supports_checkpoint: bool = False


def _build_file_action_map(default_max_age_s: int) -> dict[str, FileAction]:
    actions = {
        # System
        # Updates the device label map from cached files.
        EXTADDR_DEVICE_LABEL_MAP_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["device-label", "--maintain", "--apply", "--json", "--summary"],
            action_cost_s=2,
            supports_checkpoint=True,
        ),

        # mdns
        # Fetches mDNS using zeroconf.
        MDNS_SCOPES_THREAD_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["mdns", "thread"], action_cost_s=20, force_async=True,
            supports_checkpoint=True,
        ),
        MDNS_SCOPES_BR_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["mdns", "br"], action_cost_s=10, force_async=True,
            supports_checkpoint=True,
        ),
        MDNS_SCOPES_HAP_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["mdns", "hap"], action_cost_s=10, force_async=True,
            supports_checkpoint=True,
        ),
        MDNS_SCOPES_MATTER_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["mdns", "matter"], action_cost_s=20, force_async=True,
            supports_checkpoint=True,
        ),

        # otbr-cli
        # Single ot-ctl commands — near-instant.
        OTBR_CLI_THREAD_NETWORK_INFO_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-cli", "thread-network-info"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_CLI_ROUTER_TABLE_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-cli", "router-table"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        # meshdiag topology may consume the full 30 s ot-ctl command timeout.
        OTBR_CLI_MESHDIAG_TOPOLOGY_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "meshdiag", "topology"],
            action_cost_s=30,
            force_async=True,
            supports_checkpoint=True,
        ),
        # Per-router meshdiag commands — ~1–2 s each router; 90 s for ~50-router network.
        # force_async=True: 90 s exceeds the browser-safe synchronous limit (~30 s).
        OTBR_CLI_MESHDIAG_ROUTER_CHILDIP6_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "meshdiag", "childip6"],
            action_cost_s=60,
            force_async=True,
            supports_checkpoint=True,
        ),
        OTBR_CLI_MESHDIAG_ROUTER_CHILDTABLES_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "meshdiag", "childtable"],
            action_cost_s=60,
            force_async=True,
            supports_checkpoint=True,
        ),
        OTBR_CLI_MESHDIAG_ROUTER_NEIGHBORTABLES_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "meshdiag", "routerneighbortable"],
            action_cost_s=90,  # ~1–2 s per router
            force_async=True,
            supports_checkpoint=True,
        ),
        # networkdiag — TLV request per router with retries; up to ~10 min on large networks.
        OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "networkdiag", "fetch-all"],
            action_cost_s=90,
            force_async=True,
            supports_checkpoint=True,
        ),
        OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "networkdiag", "multicast-network"],
            action_cost_s=30,
            force_async=True,
            supports_checkpoint=True,
        ),
        # networkdiag multicast-neighbors — TLV request per router with retries; up to ~16 seconds on large networks.
        OTBR_CLI_NETWORKDIAG_MULTICAST_NEIGHBORS_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-cli", "networkdiag", "multicast-neighbors"],
            action_cost_s=30,
            force_async=True,
            supports_checkpoint=True,
        ),

        # otbr-restapi
        # REST API downloads — single HTTP call, near-instant.
        OTBR_RESTAPI_DATASET_ACTIVE_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "download"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DEVICES_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "download"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DIAGNOSTICS_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "download"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DEVICES_LIST_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "devices", "list"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DEVICES_FETCH_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["otbr-restapi", "devices", "fetch"],
            action_cost_s=45,
            force_async=True,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "diagnostics", "list"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_ACTIONS_LIST_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["otbr-restapi", "actions", "list"], action_cost_s=2,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=[
                "otbr-restapi", "mesh-diagnostics", "fetch-all",
                "--routers-only", "--items-only", "--preserve-diagnostics",
            ],
            action_cost_s=180,
            force_async=True,
            supports_checkpoint=True,
        ),
        OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=[
                "otbr-restapi", "diagnostics", "fetch-all",
                "--items-only", "--no-basic-fallback",
            ],
            action_cost_s=120,
            force_async=True,
            supports_checkpoint=True,
        ),

        # Home Assistant Matter Server WebSocket snapshots share one controller lock.
        HA_MATTER_WS_SERVER_INFO_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "server-info"],
            action_cost_s=2,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "devices", "fetch-all"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_DIAGNOSTICS_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "diagnostics", "fetch-all"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_MESH_DIAGNOSTICS_FETCH_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "mesh-diagnostics", "fetch-all"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_TOPOLOGY_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "topology"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_DASHBOARD_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "dashboard"],
            action_cost_s=5,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_COLLECTION_OUTCOME_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "all"],
            action_cost_s=5,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_THREAD_BORDER_ROUTERS_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "thread", "border-routers"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        HA_MATTER_WS_NETWORK_TOPOLOGY_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["ha-matter-ws", "network-topology"],
            action_cost_s=2,
            force_async=True,
            supports_checkpoint=True,
        ),
        THREAD_WATCH_DEVICES_FILENAME: FileAction(
            max_age_s=default_max_age_s,
            action=["thread-watch", "--no-stdout-json", "devices", "fetch-all"],
            action_cost_s=2,
            force_async=True,
        ),
        THREAD_WATCH_SCOPE_FILENAME: FileAction(
            max_age_s=default_max_age_s, action="STATIC", action_cost_s=0
        ),

        # Eve App
        # Eve topology exports — externally managed static files.
        "Eve Thread Network Layout.evethreadlayout": FileAction(
            max_age_s=default_max_age_s, action="STATIC", action_cost_s=2
        ),
        EVE_TOPOLOGY_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["process-eve"], action_cost_s=2,
            supports_checkpoint=True,
        ),

        # Thread Tools app — externally managed static file.
        THREAD_TOOLS_DIAGNOSTICS_FILENAME: FileAction(
            max_age_s=default_max_age_s, action="STATIC", action_cost_s=2
        ),

        # Pre-merged output — produced by merge_dataset; treated as static here.
        MERGED_TOPOLOGY_ALL_FILENAME: FileAction(
            max_age_s=default_max_age_s, action=["merge-dataset"], action_cost_s=5,
            supports_checkpoint=True,
        ),
    }
    for entry in load_dataset_catalog()["datasets"]:
        if "unified" not in entry:
            continue
        recipe = entry["unified"]
        row_file = entry["files"][0]
        actions[row_file] = FileAction(
            max_age_s=default_max_age_s,
            action=["unify-dataset", "--dataset", entry["value"], "--allow-partial", "--json"],
            action_cost_s=40, force_async=True,
        )
        for filename in (recipe["reportFile"], recipe["outcomeFile"], recipe["identityFile"],
                         row_file.removesuffix(".json") + ".network.json"):
            if filename is not None:
                actions[filename] = FileAction(max_age_s=default_max_age_s, action="STATIC", action_cost_s=0)
    return actions


def _unified_entry_for_file(filename: str) -> dict | None:
    for entry in load_dataset_catalog()["datasets"]:
        recipe = entry.get("unified")
        if recipe is not None and filename in {
            entry["files"][0], recipe["reportFile"], recipe["outcomeFile"], recipe["identityFile"],
            entry["files"][0].removesuffix(".json") + ".network.json",
        }:
            return entry
    return None


FILE_ACTION_MAP: dict[str, FileAction] = _build_file_action_map(
    TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT
)


# Normalised lowercase lookup table built once at import time so that
# get_file_action() is O(1) instead of O(n) for every request.
_FILE_ACTION_MAP_LOWER: dict[str, FileAction] = {
    k.lower(): v for k, v in FILE_ACTION_MAP.items()
}


# FileAction used for checkpoint partial files served via /api/data/{checkpoint_filename}.
# max_age_s=0: clients must always re-fetch; checkpoints are transient and change frequently.
# action="STATIC": serve file if present, 404 if absent; never trigger a regen subprocess.
_CHECKPOINT_FILE_ACTION = FileAction(max_age_s=0, action="STATIC", action_cost_s=0)


def _build_checkpoint_filename_set(file_action_map: dict[str, FileAction]) -> set[str]:
    """Return lowercase checkpoint filenames for entries that opt in."""
    return {
        create_checkpoint_filename(filename).lower()
        for filename, fa in file_action_map.items()
        if fa.supports_checkpoint
    }


# Set of lowercase checkpoint filenames (e.g. 'td-otbr-cli-networkdiag-fetch-all.partial.json').
# Used by _resolve_and_validate for O(1) checkpoint acceptance without a FILE_ACTION_MAP entry.
_CHECKPOINT_FILENAMES: set[str] = _build_checkpoint_filename_set(FILE_ACTION_MAP)


def _set_default_file_cache_max_age(max_age_s: int) -> None:
    """Rebuild FILE_ACTION_MAP and derived lookup tables with a new default."""
    global FILE_ACTION_MAP, _FILE_ACTION_MAP_LOWER, _CHECKPOINT_FILENAMES
    FILE_ACTION_MAP = _build_file_action_map(max_age_s)
    _FILE_ACTION_MAP_LOWER = {k.lower(): v for k, v in FILE_ACTION_MAP.items()}
    _CHECKPOINT_FILENAMES = _build_checkpoint_filename_set(FILE_ACTION_MAP)


def get_file_action(filename: str) -> FileAction | None:
    """Case-insensitive O(1) lookup in FILE_ACTION_MAP.

    Returns the matching FileAction, or None if the filename is unknown.
    """
    return _FILE_ACTION_MAP_LOWER.get(filename.lower())


def is_file_fresh(file_path: Path, max_age_s: int) -> bool:
    """Return True if *file_path* exists and its mtime is within *max_age_s* seconds."""
    try:
        mtime = file_path.stat().st_mtime
    except FileNotFoundError:
        return False
    return (time.time() - mtime) < max_age_s


def parse_request_cache_control(header_value: str | None) -> dict:
    """Parse a Cache-Control request header string into a dict.

    Examples::

        parse_request_cache_control("no-cache")
        # -> {"no-cache": True}

        parse_request_cache_control("max-age=600, no-store")
        # -> {"max-age": 600, "no-store": True}

        parse_request_cache_control(None)
        # -> {}
    """
    if not header_value:
        return {}
    result: dict = {}
    for directive in header_value.split(","):
        directive = directive.strip()
        if "=" in directive:
            name, _, value = directive.partition("=")
            name = name.strip().lower()
            value = value.strip()
            try:
                result[name] = int(value)
            except ValueError:
                result[name] = value
        else:
            result[directive.lower()] = True
    return result


def _parse_request_max_age(value: object) -> int | None:
    if value is None:
        return None
    if isinstance(value, str):
        token = value.strip()
        if len(token) >= 2 and token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        if token.isascii() and token.isdecimal():
            return int(token)
    elif isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    raise ValueError("max-age must be a non-negative integer")


def build_cache_response_headers(max_age_s: int, file_mtime: float) -> dict[str, str]:
    """Return HTTP response headers for cache control.

    Returns a dict with ``Cache-Control`` and ``Last-Modified`` headers.
    ``Last-Modified`` reflects the file's actual modification time so that
    conditional GET (``If-Modified-Since``) works correctly.
    """
    last_modified = email.utils.formatdate(file_mtime, usegmt=True)
    return {
        "Cache-Control": f"no-cache, max-age={max_age_s}",
        "Last-Modified": last_modified,
    }


# ---------------------------------------------------------------------------
# End
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# aiohttp async server
# ---------------------------------------------------------------------------

# Ensure .mjs and other types are served with the right Content-Type on
# minimal container images where the OS mime database may be absent.
mimetypes.add_type("application/javascript", ".js")
mimetypes.add_type("application/javascript", ".mjs")
mimetypes.add_type("application/json", ".json")
mimetypes.add_type("text/css", ".css")
mimetypes.add_type("text/html", ".html")

# Keyed by *filename*; value is the asyncio.Task running run_td_cli for that file.
# Serves two purposes for the short-cost synchronous path:
#   1. Deduplication key — detect whether this exact file is already being generated.
#   2. Awaitable handle — late-arriving requests for the same file can join (await)
#      the in-flight task instead of spawning a second subprocess.
# Note: source-level serialization (preventing two different files of the same source
# from running concurrently) is handled separately via _source_locks / _get_source_lock.
_active_processes: dict[str, "asyncio.Task[int | None]"] = {}

# Keyed by source name (action[0], e.g. "otbr-cli", "mdns", "otbr-restapi").
# Each lock serializes all td_cli subprocesses for that source so that only one
# runs at a time, preventing hardware/socket conflicts in the underlying CLI layer.
# In a long-lived server with many unique source keys this dict could grow
# unbounded. If that becomes a concern, add periodic cleanup (e.g. evict locks
# that are not locked and have not been used recently).
_source_locks: dict[str, asyncio.Lock] = {}


def _get_source_lock(source: str) -> asyncio.Lock:
    """Return the asyncio.Lock for *source*, creating it lazily if absent."""
    if source not in _source_locks:
        _source_locks[source] = asyncio.Lock()
    return _source_locks[source]


# async job tracking
_LONG_COST_THRESHOLD_S = 300  # actions with cost > this get 202 + polling

# Phase 1 contract: explicit job status model used by polling/cancel APIs.
JOB_STATUS_RUNNING = "running"
JOB_STATUS_CANCELLING = "cancelling"
JOB_STATUS_CANCELLED = "cancelled"
JOB_STATUS_DONE = "done"
JOB_STATUS_ERROR = "error"

_JOB_TERMINAL_STATUSES: set[str] = {
    JOB_STATUS_CANCELLED,
    JOB_STATUS_DONE,
    JOB_STATUS_ERROR,
}

_JOB_CANCELLABLE_STATUSES: set[str] = {JOB_STATUS_RUNNING}


@dataclasses.dataclass
class JobStatus:
    job_id: str
    filename: str
    # "running" | "cancelling" | "cancelled" | "done" | "error"
    status: str
    kind: str = "data"
    source: str = ""
    detail: str = ""
    task: str | None = None
    dataset: str | None = None
    result: dict[str, object] | None = None
    created_at: float = dataclasses.field(default_factory=time.time)
    progress: dict[str, object] | None = None
    mode: str | None = None
    workflow_owner: Scheduler | None = None


@dataclasses.dataclass
class JobRuntime:
    """In-memory runtime handles for a long-cost job."""

    job_id: str
    filename: str
    source: str
    task: "asyncio.Task[None]"
    process: "asyncio.subprocess.Process | None" = None


@dataclasses.dataclass
class DeviceActionJobStatus:
    job_id: str
    invocation_id: str
    request: DeviceActionRequest
    status: str
    result: dict[str, object] | None = None
    detail: str = ""
    created_at: float = dataclasses.field(default_factory=time.time)


@dataclasses.dataclass
class DeviceActionJobRuntime:
    job_id: str
    source: str
    task: "asyncio.Task[None]"
    process: "asyncio.subprocess.Process | None" = None


def _is_terminal_job_status(status: str) -> bool:
    """Return True when *status* is a terminal job state."""
    return status in _JOB_TERMINAL_STATUSES


def _is_cancellable_job_status(status: str) -> bool:
    """Return True when *status* is currently cancellable."""
    return status in _JOB_CANCELLABLE_STATUSES


def _build_job_poll_body(job: JobStatus) -> dict[str, object]:
    """Build JSON payload for GET /api/job/{job_id} based on status."""
    metadata = {
        key: value for key, value in {
            "task": job.task,
            "dataset": job.dataset,
        }.items() if value is not None
    }
    if job.progress is not None:
        metadata.update(progress=job.progress, mode=job.mode, kind=job.kind)
        if job.result is not None:
            metadata["result"] = job.result
    if job.status == JOB_STATUS_RUNNING:
        return {"status": JOB_STATUS_RUNNING, **metadata}
    if job.status == JOB_STATUS_CANCELLING:
        return {"status": JOB_STATUS_CANCELLING, **metadata}
    if job.status == JOB_STATUS_CANCELLED:
        return {"status": JOB_STATUS_CANCELLED, "detail": job.detail, **metadata}
    if job.status == JOB_STATUS_DONE:
        body: dict[str, object] = {"status": JOB_STATUS_DONE, **metadata}
        if job.filename:
            body["filename"] = job.filename
        if job.result is not None:
            body["result"] = job.result
        return body
    # Unknown statuses are surfaced as error payloads to keep polling robust.
    if job.status != JOB_STATUS_ERROR:
        return {
            "status": JOB_STATUS_ERROR,
            "detail": f"Unknown job status: {job.status}",
            **metadata,
        }
    return {"status": JOB_STATUS_ERROR, "detail": job.detail, **metadata}


def _to_epoch_ms(ts: float) -> int:
    """Convert a POSIX timestamp in seconds to integer epoch milliseconds."""
    return int(ts * 1000)


def _file_has_checkpoint(filename: str) -> bool:
    file_action = get_file_action(filename)
    return file_action is not None and file_action.supports_checkpoint


def _build_checkpoint_poll_metadata(filename: str, data_dir: Path) -> dict[str, object]:
    """Build additive checkpoint metadata for a running long-cost job.

    Metadata fields are omitted when inputs are unavailable. The caller is
    expected to attach this only for non-terminal in-progress polling states.
    """
    if not _file_has_checkpoint(filename):
        return {}
    checkpoint_filename = create_checkpoint_filename(filename)
    checkpoint_path = data_dir / checkpoint_filename
    final_path = data_dir / filename

    metadata: dict[str, object] = {
        "checkpoint_filename": checkpoint_filename,
        "final_last_modified_if_exists": None,
    }

    final_mtime: float | None = None
    checkpoint_mtime: float | None = None

    try:
        final_mtime = final_path.stat().st_mtime
        metadata["final_last_modified_if_exists"] = _to_epoch_ms(final_mtime)
    except FileNotFoundError:
        pass

    try:
        checkpoint_mtime = checkpoint_path.stat().st_mtime
    except FileNotFoundError:
        return metadata

    metadata["checkpoint_last_modified"] = _to_epoch_ms(checkpoint_mtime)
    metadata["checkpoint_is_newer_than_final"] = (
        final_mtime is None or checkpoint_mtime > final_mtime
    )
    return metadata


def _set_job_runtime_process(
    job_id: str,
    process: "asyncio.subprocess.Process | None",
) -> None:
    """Set or clear the active subprocess handle for *job_id*."""
    runtime = _job_runtime_registry.get(job_id)
    if runtime is not None:
        runtime.process = process


def _clear_job_runtime(job_id: str) -> None:
    """Drop runtime tracking for *job_id* and remove reverse task index."""
    runtime = _job_runtime_registry.pop(job_id, None)
    if runtime is not None:
        _job_id_by_task.pop(runtime.task, None)


# Registry of in-flight and recently-completed jobs.
_job_registry: dict[str, JobStatus] = {}

_health_job_id_by_dataset: dict[str, str] = {}


def _release_health_job_index(dataset: str, job_id: str) -> None:
    if _health_job_id_by_dataset.get(dataset) == job_id:
        _health_job_id_by_dataset.pop(dataset, None)


# Phase 2 runtime index: O(1) lookup of active job task/process by job_id.
_job_runtime_registry: dict[str, JobRuntime] = {}

# Reverse index used by done-callback to clean up job runtime state in O(1).
_job_id_by_task: dict["asyncio.Task[None]", str] = {}

# Anchor set that keeps references to fire-and-forget background Tasks so the
# garbage collector cannot collect them before they complete (CPython allows GC
# of Task objects that have no other referents).
_background_tasks: set["asyncio.Task[None]"] = set()

_device_action_job_registry: dict[str, DeviceActionJobStatus] = {}
_device_action_runtime_registry: dict[str, DeviceActionJobRuntime] = {}
_device_action_job_id_by_task: dict["asyncio.Task[None]", str] = {}
_device_action_background_tasks: set["asyncio.Task[None]"] = set()

# Cleanup schedule for the job registry.
_JOB_TTL_S = 900       # evict completed/errored jobs after 15 minutes
_CLEANUP_INTERVAL_S = 60  # run eviction sweep every 60 seconds
_JOB_CANCEL_GRACE_DETAIL = "Cancellation requested by client."
_PROCESS_TERMINATE_GRACE_S = 2.0
_JOB_LIST_LIMIT = 500
_NIGHTLY_REFRESH_CONFLICT = "Nightly collection is active or began while this refresh was queued. Retry manually after the nightly run."
_NIGHTLY_LOCKS = (
    "ha-matter-ws", "health", "mdns", "merge-dataset", "otbr-cli",
    "otbr-restapi", "process-eve", "thread-watch", "unify-dataset",
)


def _active_workflow(scheduler: Scheduler | None, *, nightly_only: bool = False) -> JobStatus | None:
    if scheduler is None:
        return None
    return next((
        job for job in _job_registry.values()
        if job.workflow_owner is scheduler
        and (not nightly_only or job.kind == "scheduler")
        and not _is_terminal_job_status(job.status)
    ), None)


def _refresh_blocked(scheduler: Scheduler | None, epoch: int | None = None) -> bool:
    return scheduler is not None and (
        (epoch is not None and epoch != scheduler.admission_epoch)
        or _active_workflow(scheduler, nightly_only=True) is not None
    )


def _nightly_conflict() -> aiohttp.web.Response:
    return aiohttp.web.json_response(
        {"error": _NIGHTLY_REFRESH_CONFLICT}, status=409,
        headers={"Cache-Control": "no-store"},
    )


def _mark_job_cancelled(job: JobStatus) -> None:
    if job.status not in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}:
        return
    job.status = JOB_STATUS_CANCELLED
    if not job.detail:
        job.detail = _JOB_CANCEL_GRACE_DETAIL


def _mark_device_action_job_cancelled(job: DeviceActionJobStatus) -> None:
    if job.status not in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}:
        return
    job.status = JOB_STATUS_CANCELLED
    if not job.detail:
        job.detail = _JOB_CANCEL_GRACE_DETAIL
    action_request = job.request
    job.result = {
        "action": action_request.action,
        "targetKind": (
            "matter-node" if action_request.node_id is not None else action_request.family
        ),
        "target": (
            action_request.node_id if action_request.node_id is not None else action_request.target
        ),
        "status": "cancelled",
    }


def _on_background_task_done(task: "asyncio.Task[None]") -> None:
    """Done-callback: discard the task from the anchor set and log any exception."""
    _background_tasks.discard(task)

    job_id = _job_id_by_task.pop(task, None)
    if job_id is not None:
        job = _job_registry.get(job_id)
        if job is not None:
            if task.cancelled():
                _mark_job_cancelled(job)
            if job.dataset and _is_terminal_job_status(job.status):
                _release_health_job_index(job.dataset, job_id)
        _clear_job_runtime(job_id)

    if not task.cancelled():
        exc = task.exception()
        if exc is not None:
            logging.error(
                "Background job task raised an unhandled exception: %s",
                exc,
                exc_info=exc,
            )


async def _cleanup_job_registry_loop() -> None:
    """Periodically evict completed/errored jobs older than _JOB_TTL_S."""
    while True:
        await asyncio.sleep(_CLEANUP_INTERVAL_S)
        now = time.time()
        expired = [
            jid
            for jid, j in list(_job_registry.items())
            if _is_terminal_job_status(j.status) and (now - j.created_at) > _JOB_TTL_S
        ]
        for jid in expired:
            job = _job_registry.get(jid)
            if job is not None and job.dataset:
                _release_health_job_index(job.dataset, jid)
            _job_registry.pop(jid, None)
            _clear_job_runtime(jid)
        expired_action_jobs = [
            jid
            for jid, job in list(_device_action_job_registry.items())
            if _is_terminal_job_status(job.status)
            and (now - job.created_at) > _JOB_TTL_S
        ]
        for jid in expired_action_jobs:
            _device_action_job_registry.pop(jid, None)
            _device_action_runtime_registry.pop(jid, None)
        if expired:
            logging.debug(
                "Evicted %d expired job(s) from registry", len(expired))
        if expired_action_jobs:
            logging.debug(
                "Evicted %d expired device action job(s)",
                len(expired_action_jobs),
            )


def _safe_filename(filename: str) -> bool:
    """Return True if *filename* contains no path-traversal characters."""
    return (
        bool(filename)
        and "/" not in filename
        and "\\" not in filename
        and ".." not in filename
        and "\x00" not in filename
    )


async def run_td_cli(
    action_args: list[str],
    data_dir: Path,
    *,
    timeout_s: float | None = None,
    on_process_started: "Callable[[asyncio.subprocess.Process], None] | None" = None,
    on_process_ended: "Callable[[], None] | None" = None,
    on_stdout: "Callable[[bytes], None] | None" = None,
    input_data: bytes | None = None,
) -> int:
    """Invoke td_cli.py as a subprocess and return its exit code.

    *timeout_s* is the hard wall-clock deadline for the subprocess.  When the
    deadline expires the process is killed and ``asyncio.TimeoutError`` is
    re-raised to the caller.  Pass ``None`` (the default) to disable the
    timeout.
    """
    td_cli_path = Path(__file__).parent / "td_cli.py"
    safe_action_args = redact_command_args(action_args)
    logging.debug("Spawning subprocess: %s %s %s",
                  sys.executable,
                  td_cli_path,
                  " ".join(safe_action_args))
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(td_cli_path),
        "--datadir", str(data_dir),  # must precede action_args so td_cli.py's
        *action_args,                # top-level parser captures it before subcommand delegation
        **({"stdin": asyncio.subprocess.PIPE} if input_data is not None else {}),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    if on_process_started is not None:
        on_process_started(process)
    _t0 = time.monotonic()
    try:
        communication = process.communicate(input_data) if input_data is not None else process.communicate()
        if timeout_s is not None:
            stdout, stderr = await asyncio.wait_for(
                communication, timeout=timeout_s
            )
        else:
            stdout, stderr = await communication
    except asyncio.CancelledError:
        logging.info(
            "Subprocess cancelled; terminating process (args: %s)",
            " ".join(safe_action_args),
        )
        try:
            signal_subprocess(process, force=False)
            try:
                await asyncio.wait_for(process.communicate(), timeout=_PROCESS_TERMINATE_GRACE_S)
            except asyncio.TimeoutError:
                logging.warning("Subprocess did not terminate gracefully; killing process group")
                signal_subprocess(process, force=True)
                try:
                    await asyncio.wait_for(process.communicate(), timeout=_PROCESS_TERMINATE_GRACE_S)
                except asyncio.TimeoutError:
                    logging.error("Subprocess cleanup unconfirmed after cancellation")
                    close_subprocess_pipes(process)
        finally:
            raise
    except asyncio.TimeoutError:
        logging.warning(
            "Subprocess timed out after %.1f s (args: %s); killing process",
            timeout_s,
            f"{sys.executable} {td_cli_path} {' '.join(safe_action_args)}",
            )
        signal_subprocess(process, force=True)
        try:
            await asyncio.wait_for(process.communicate(), timeout=_PROCESS_TERMINATE_GRACE_S)
        except asyncio.TimeoutError:
            logging.error("Subprocess cleanup unconfirmed after timeout")
            close_subprocess_pipes(process)
        raise
    finally:
        if on_process_ended is not None:
            on_process_ended()
        logging.debug(
            "Subprocess elapsed %.3f s  %s %s %s",
            time.monotonic() - _t0,
            sys.executable,
            td_cli_path,
            " ".join(safe_action_args)
        )
    if on_stdout is not None:
        on_stdout(stdout)
    relay_extra = {"td_file_omit": True} if "--log-thread-secrets" in action_args else None
    if stdout:
        logging.info(
            "td_cli stdout: %s",
            redact_sensitive_output(stdout.decode(errors="replace")),
            extra=relay_extra,
        )
    if stderr:
        logging.warning(
            "td_cli stderr: %s",
            redact_sensitive_output(stderr.decode(errors="replace")),
            extra=relay_extra,
        )
    return process.returncode  # type: ignore[return-value]


_DEVICE_ACTION_OUTPUT_LIMIT_BYTES = 64 * 1024
_HEALTH_PROCESS_OUTPUT_LIMIT_BYTES = 2 * 1024 * 1024


async def _read_bounded_stream(
    stream: "asyncio.StreamReader | None",
    limit: int = _DEVICE_ACTION_OUTPUT_LIMIT_BYTES,
) -> bytes:
    if stream is None:
        return b""
    retained = bytearray()
    while True:
        chunk = await stream.read(8192)
        if not chunk:
            break
        remaining = limit - len(retained)
        if remaining > 0:
            retained.extend(chunk[:remaining])
    return bytes(retained)


async def run_device_action_cli(
    action_args: list[str],
    data_dir: Path,
    *,
    timeout_s: float,
    output_limit_bytes: int = _DEVICE_ACTION_OUTPUT_LIMIT_BYTES,
    on_process_started: "Callable[[asyncio.subprocess.Process], None] | None" = None,
    on_process_ended: "Callable[[], None] | None" = None,
) -> tuple[int, bytes, bytes, float]:
    """Run one allowlisted action with bounded capture and child cleanup."""
    td_cli_path = Path(__file__).parent / "td_cli.py"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(td_cli_path),
        "--datadir",
        str(data_dir),
        *action_args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    if on_process_started is not None:
        on_process_started(process)
    started = time.monotonic()
    try:
        stdout_task = asyncio.create_task(
            _read_bounded_stream(process.stdout, output_limit_bytes)
        )
        stderr_task = asyncio.create_task(
            _read_bounded_stream(process.stderr, output_limit_bytes)
        )
        try:
            await asyncio.wait_for(process.wait(), timeout=timeout_s)
            remaining = max(0, timeout_s - (time.monotonic() - started))
            _, pending = await asyncio.wait((stdout_task, stderr_task), timeout=remaining)
            if pending:
                raise asyncio.TimeoutError
            stdout, stderr = stdout_task.result(), stderr_task.result()
        except (asyncio.CancelledError, asyncio.TimeoutError):
            signal_subprocess(process, force=False)
            try:
                await asyncio.wait_for(
                    process.wait(), timeout=_PROCESS_TERMINATE_GRACE_S
                )
            except asyncio.TimeoutError:
                signal_subprocess(process, force=True)
                try:
                    await asyncio.wait_for(process.wait(), timeout=_PROCESS_TERMINATE_GRACE_S)
                except asyncio.TimeoutError:
                    logging.error("Subprocess cleanup unconfirmed: child wait timed out")
                    close_subprocess_pipes(process)
            try:
                await asyncio.wait_for(
                    asyncio.gather(stdout_task, stderr_task, return_exceptions=True),
                    timeout=_PROCESS_TERMINATE_GRACE_S,
                )
            except asyncio.TimeoutError:
                logging.error("Subprocess cleanup unconfirmed: output pipes did not close")
                signal_subprocess(process, force=True)
                close_subprocess_pipes(process)
            raise
        return (
            int(process.returncode or 0),
            stdout,
            stderr,
            time.monotonic() - started,
        )
    finally:
        if on_process_ended is not None:
            on_process_ended()


# ---------------------------------------------------------------------------
# R1b — pure freshness / regen decision (no asyncio, no shared state)
# ---------------------------------------------------------------------------

def _should_regenerate(
    file_path: Path,
    file_action: "FileAction",
    no_cache: bool,
    request_max_age_s: int | None = None,
) -> bool:
    """Return True if the dynamic file needs to be (re)generated.

    True when the file is absent, ``no_cache`` is set, or the cached copy is stale.
    Callers must not call this for STATIC actions.
    """
    max_age_s = (
        request_max_age_s
        if request_max_age_s is not None and request_max_age_s >= 0
        else file_action.max_age_s
    )
    return (
        not file_path.is_file()
        or no_cache
        or not is_file_fresh(file_path, max_age_s)
    )


# ---------------------------------------------------------------------------
# R1a — pure validation / lookup helper (no asyncio, no shared state)
# ---------------------------------------------------------------------------

def _resolve_and_validate(filename: str, data_dir: Path) -> tuple["FileAction", Path]:
    """Validate *filename* and return ``(file_action, file_path)``.

    Raises ``HTTPNotFound`` for path-traversal attempts or unknown filenames.
    Does NOT check whether the file exists on disk.

    Checkpoint partial files (e.g. *.partial.json) are accepted when their
    FILE_ACTION_MAP entry opts in. They are served as
    STATIC with max_age_s=0; a 404 is returned when the file is absent.
    """
    if not _safe_filename(filename):
        raise aiohttp.web.HTTPNotFound()
    canonical_thread_watch = _THREAD_WATCH_CANONICAL_FILENAMES.get(filename.lower())
    file_action = get_file_action(filename)
    if file_action is None:
        if filename.lower() not in _CHECKPOINT_FILENAMES:
            raise aiohttp.web.HTTPNotFound(reason=f"Unknown filename: {filename}")
        file_action = _CHECKPOINT_FILE_ACTION
    return file_action, data_dir / (canonical_thread_watch or filename)


@dataclasses.dataclass(frozen=True)
class _ThreadWatchCacheState:
    pair: ThreadWatchVerifiedPair | None
    error: ThreadWatchCacheError | None = None


def _inspect_thread_watch_cache(file_path: Path) -> _ThreadWatchCacheState | None:
    filename = _THREAD_WATCH_CANONICAL_FILENAMES.get(file_path.name.lower())
    if filename is None:
        return None
    snapshot_path = file_path.with_name(THREAD_WATCH_DEVICES_FILENAME)
    if not snapshot_path.is_file():
        if filename == THREAD_WATCH_SCOPE_FILENAME:
            raise aiohttp.web.HTTPNotFound(
                reason=f"Static file not found: {THREAD_WATCH_DEVICES_FILENAME}"
            )
        return _ThreadWatchCacheState(None)
    try:
        return _ThreadWatchCacheState(read_thread_watch_pair(snapshot_path))
    except ThreadWatchCacheError as exc:
        if filename == THREAD_WATCH_SCOPE_FILENAME:
            raise _thread_watch_cache_conflict(exc) from exc
        return _ThreadWatchCacheState(None, exc)
    return _ThreadWatchCacheState("snapshot", pair, None)


def _thread_watch_cache_conflict(exc: ThreadWatchCacheError) -> aiohttp.web.HTTPConflict:
    return aiohttp.web.HTTPConflict(
        reason=f"Thread Watch cache is invalid: {exc.reason}"
    )


def _reject_invalid_thread_watch_cache(
    request: aiohttp.web.Request,
    state: _ThreadWatchCacheState | None,
    *,
    only_if_cached: bool,
) -> None:
    if (
        state is None
        or state.error is None
        or not (
            only_if_cached
            or request.headers.get("If-None-Match") is not None
            or request.headers.get("If-Modified-Since") is not None
        )
    ):
        return
    raise _thread_watch_cache_conflict(state.error) from state.error


def _should_regenerate_data_file(
    file_path: Path,
    file_action: FileAction,
    no_cache: bool,
    request_max_age_s: int | None,
    thread_watch: _ThreadWatchCacheState | None,
) -> bool:
    if thread_watch is None:
        return _should_regenerate(
            file_path, file_action, no_cache, request_max_age_s
        )
    if thread_watch.pair is None:
        return True
    max_age_s = (
        request_max_age_s
        if request_max_age_s is not None and request_max_age_s >= 0
        else file_action.max_age_s
    )
    return (
        no_cache
        or (time.time() - thread_watch.pair.publication_mtime) >= max_age_s
    )


# ---------------------------------------------------------------------------
# R2a — long-cost (202 + polling) dispatch
# (touches _job_registry, _background_tasks, _job_runtime_registry)
# ---------------------------------------------------------------------------

async def _dispatch_long_cost(
    filename: str,
    action_args: list[str],
    data_dir: Path,
    file_action: "FileAction",
    scheduler: Scheduler | None = None,
) -> aiohttp.web.Response:
    """Dispatch a long-cost or force_async action via 202 + polling.

    Deduplicates against an already-running job for the same filename.
    Spawns a background Task anchored in ``_background_tasks``.
    Returns a 202 Response immediately.
    Touches: ``_job_registry``, ``_background_tasks``,
    ``_job_runtime_registry``.
    """
    epoch = scheduler.admission_epoch if scheduler else None
    # Re-use an existing job for the same filename if already running.
    existing_job = next(
        (
            j for j in _job_registry.values()
            if j.filename == filename and j.status == JOB_STATUS_RUNNING
        ),
        None,
    )
    if existing_job is not None:
        job_id = existing_job.job_id
    else:
        job_id = str(uuid.uuid4())
        job = JobStatus(
            job_id=job_id,
            filename=filename,
            status=JOB_STATUS_RUNNING,
            kind="data",
            source=action_args[0],
        )
        _job_registry[job_id] = job

        async def _run_job(
            jid: str = job_id,
            args: list[str] = action_args,
            ddir: Path = data_dir,
            tmo: float = file_action.action_cost_s * TD_ACTION_COST_FACTOR,
        ) -> None:
            try:
                # Acquire per-source lock so that only one long-cost subprocess
                # per source runs at a time.  The 202 was already returned to the
                # client; this serialization is transparent to the caller.
                source = args[0]
                async with _get_source_lock(source):
                    # Cancellation may happen while queued on the source lock.
                    j = _job_registry.get(jid)
                    if j is None:
                        return
                    if j.status == JOB_STATUS_CANCELLING:
                        _mark_job_cancelled(j)
                        return
                    if _refresh_blocked(scheduler, epoch):
                        j.status = JOB_STATUS_ERROR
                        j.detail = _NIGHTLY_REFRESH_CONFLICT
                        return

                    try:
                        exit_code = await run_td_cli(
                            args,
                            ddir,
                            timeout_s=tmo,
                            on_process_started=lambda process: _set_job_runtime_process(
                                jid, process
                            ),
                            on_process_ended=lambda: _set_job_runtime_process(jid, None),
                        )
                    except TypeError as exc:
                        # Backward-compatible fallback for tests/mocks that
                        # patch run_td_cli with the older signature.
                        if (
                            "on_process_started" not in str(exc)
                            and "on_process_ended" not in str(exc)
                        ):
                            raise
                        exit_code = await run_td_cli(args, ddir, timeout_s=tmo)
                    if exit_code == 0 and args[0] == "unify-dataset":
                        entry = _unified_entry_for_file(filename)
                        if entry is None:
                            raise UnifiedDatasetError("Missing Unified action recipe")
                        report = read_generation(ddir, entry)
                        j.result = {
                            "materializationState": report["materializationState"],
                            "healthState": report["healthState"],
                            "coverage": report["coverage"],
                            "generationId": report["generationId"],
                        }
            except asyncio.CancelledError:
                j = _job_registry.get(jid)
                if j is not None:
                    _mark_job_cancelled(j)
                raise
            except Exception as exc:
                j = _job_registry.get(jid)
                if j is not None:
                    j.status = JOB_STATUS_ERROR
                    j.detail = (
                        f"{type(exc).__name__}: "
                        f"{redact_sensitive_text(str(exc))}"
                    )[:512]
                return

            j = _job_registry.get(jid)
            if j is None:
                return
            if j.status == JOB_STATUS_CANCELLING:
                _mark_job_cancelled(j)
                return
            if exit_code == 0:
                j.status = JOB_STATUS_DONE
            else:
                j.status = JOB_STATUS_ERROR
                j.detail = f"td_cli exit code {exit_code}"

        _t = asyncio.create_task(_run_job())
        _job_runtime_registry[job_id] = JobRuntime(
            job_id=job_id,
            filename=filename,
            source=action_args[0],
            task=_t,
        )
        _job_id_by_task[_t] = job_id
        _background_tasks.add(_t)
        _t.add_done_callback(_on_background_task_done)

    body = json.dumps(
        {"job_id": job_id, "status": JOB_STATUS_RUNNING, "filename": filename}
    )
    return aiohttp.web.Response(
        status=202,
        content_type="application/json",
        text=body,
        headers={"Location": f"/api/job/{job_id}"},
    )


# ---------------------------------------------------------------------------
# R2b — short-cost (synchronous) dispatch (touches _active_processes, _source_locks)
# ---------------------------------------------------------------------------

async def _dispatch_short_cost(
    filename: str,
    action_args: list[str],
    data_dir: Path,
    file_action: "FileAction",
    no_cache: bool,
    *,
    request_max_age_s: int | None = None,
    scheduler: Scheduler | None = None,
) -> bool:
    """Run a short-cost action synchronously, blocking until td_cli exits.

    Joins an in-flight task for the same filename when one exists.
    Acquires the per-source lock to prevent concurrent subprocess collisions.
    Raises ``HTTPBadGateway`` on subprocess failure.
    Touches: ``_active_processes``, ``_source_locks``.
    """
    file_path = data_dir / filename
    epoch = scheduler.admission_epoch if scheduler else None

    if filename in _active_processes:
        # Same file already in flight — join the existing task rather than
        # spawning a second subprocess.
        logging.info("Awaiting existing td_cli task for %s", filename)
        try:
            exit_code = await _active_processes[filename]
        except Exception as exc:
            logging.warning(
                "In-flight task for %s failed: %s",
                filename,
                redact_sensitive_text(str(exc)),
            )
            raise
        if exit_code is None:
            return False
        if exit_code != 0:
            raise aiohttp.web.HTTPBadGateway(
                reason=f"td_cli failed for {filename} (exit {exit_code})"
            )
        if not file_path.is_file():
            raise aiohttp.web.HTTPBadGateway(
                reason=f"td_cli failed for {filename}")
    else:
        # Different file but possibly same source — acquire the per-source lock
        # so that only one otbr-cli (or mdns, etc.) subprocess runs at a time.
        source = action_args[0]
        lock = _get_source_lock(source)
        async with lock:
            if _refresh_blocked(scheduler, epoch):
                return False
            # Re-check freshness: another coroutine may have generated this
            # file while we waited for the source lock.
            if _should_regenerate(file_path, file_action, no_cache, request_max_age_s):
                async def run_if_admitted() -> int | None:
                    if _refresh_blocked(scheduler, epoch):
                        return None
                    return await run_td_cli(
                        action_args,
                        data_dir,
                        timeout_s=file_action.action_cost_s * TD_ACTION_COST_FACTOR,
                    )

                task = asyncio.create_task(run_if_admitted())
                _active_processes[filename] = task
                try:
                    exit_code = await task
                finally:
                    _active_processes.pop(filename, None)
                if exit_code is None:
                    return False
                if exit_code != 0:
                    raise aiohttp.web.HTTPBadGateway(
                        reason=f"td_cli failed for {filename} (exit {exit_code})"
                    )
    return True


async def handle_data_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """GET /api/data/{filename} — serve or regenerate a data file.

    Validation and lookup  → _resolve_and_validate
    Freshness decision     → _should_regenerate
    Long-cost dispatch     → _dispatch_long_cost  (202 + polling)
    Short-cost dispatch    → _dispatch_short_cost (synchronous)
    Response building      → _build_file_response
    """
    filename = request.match_info["filename"]
    data_dir = request.app[TD_DATA_DIR_APP_KEY]
    cc = parse_request_cache_control(request.headers.get("Cache-Control"))
    no_cache = bool(cc.get("no-cache", False))
    only_if_cached = bool(cc.get("only-if-cached", False))

    file_action, file_path = _resolve_and_validate(filename, data_dir)
    scheduler = request.app.get(TD_SCHEDULER_APP_KEY)
    is_label_map = filename.lower() == EXTADDR_DEVICE_LABEL_MAP_FILENAME
    if is_label_map and scheduler is not None and scheduler.settings.device_label_mode != "apply":
        file_action = dataclasses.replace(file_action, action="STATIC")
    thread_watch = _inspect_thread_watch_cache(file_path)
    verified_pair = thread_watch.pair if thread_watch else None
    request_max_age_s = None
    if file_action.action != "STATIC":
        try:
            request_max_age_s = _parse_request_max_age(cc.get("max-age"))
        except ValueError as exc:
            raise aiohttp.web.HTTPBadRequest(
                reason="Invalid Cache-Control max-age: expected a non-negative integer"
            ) from exc

    logging.debug(">>>>>>>>>")
    logging.debug("Request for %s (no_cache=%s); file action: %s; file path: %s",
                  filename, no_cache, file_action, file_path)
    explicit_refresh = not only_if_cached and (no_cache or request_max_age_s == 0)
    _reject_invalid_thread_watch_cache(
        request, thread_watch, only_if_cached=only_if_cached
    )
    needs_regeneration = _should_regenerate_data_file(
        file_path, file_action, no_cache, request_max_age_s, thread_watch
    )

    if file_action.action == "STATIC":
        if not file_path.is_file():
            raise aiohttp.web.HTTPNotFound(
                reason=f"Static file not found: {filename}")
    elif _refresh_blocked(scheduler):
        if explicit_refresh:
            return _nightly_conflict()
        if not file_path.is_file():
            raise aiohttp.web.HTTPNotFound(
                reason=f"Cache-only data file not available: {filename}"
            )
    elif only_if_cached:
        if needs_regeneration and verified_pair is None:
            raise aiohttp.web.HTTPNotFound(
                reason=f"Cache-only data file not available: {filename}"
            )
    elif needs_regeneration:
        action_args: list[str] = list(file_action.action)  # type: ignore[arg-type]
        if (
            request.app.get(TD_LOG_THREAD_SECRETS_APP_KEY, False)
            and action_args[0] == "otbr-restapi"
        ):
            action_args.insert(1, "--log-thread-secrets")
        if is_label_map and scheduler is not None:
            action_args += ["--max-evidence-age", str(scheduler.settings.device_label_max_age)]
        if file_action.force_async or file_action.action_cost_s > _LONG_COST_THRESHOLD_S:
            return await _dispatch_long_cost(filename, action_args, data_dir, file_action, scheduler)
        try:
            admitted = await _dispatch_short_cost(
                filename, action_args, data_dir, file_action, no_cache,
                request_max_age_s=request_max_age_s, scheduler=scheduler,
            )
        except (aiohttp.web.HTTPBadGateway, TimeoutError, OSError) as exc:
            if not is_label_map or explicit_refresh or not file_path.is_file():
                raise
            logging.warning("Device label update failed; serving the saved map: %s", exc)
            admitted = True
        if is_label_map and admitted and not file_path.is_file():
            raise aiohttp.web.HTTPNotFound(reason=f"No device labels available: {filename}")
        verified_pair = None
        if not admitted:
            if explicit_refresh:
                return _nightly_conflict()
            if not file_path.is_file():
                raise aiohttp.web.HTTPNotFound(
                    reason=f"Cache-only data file not available: {filename}"
                )

    logging.debug("Serving file %s for request (no_cache=%s)", file_path, no_cache)
    logging.debug("<<<<<<<<<")

    return _build_file_response(file_path, file_action, request, thread_watch_pair=verified_pair)


def _start_workflow(
    scheduler: Scheduler,
    *,
    slot: datetime.date | None = None,
    quick: bool = False,
    maintenance_repack: bool | None = None,
) -> JobStatus | None:
    if _active_workflow(scheduler):
        return None

    maintenance = maintenance_repack is not None
    job = JobStatus(
        job_id=str(uuid.uuid4()), filename="", status=JOB_STATUS_RUNNING,
        kind="health" if maintenance else "scheduler",
        source="health" if maintenance else "scheduler",
        task=(
            ("health-purge-repack" if maintenance_repack else "health-purge")
            if maintenance else "scheduler-nightly"
        ),
        progress={"phase": "waiting"},
        mode=("quick" if quick else "full") if not maintenance else "maintenance",
        workflow_owner=scheduler,
    )
    jid = job.job_id

    async def worker() -> None:
        from td_scheduler_process import run_scheduler_cli
        from td_scheduler_workflow import run_workflow

        async def runner(args, *, timeout_s, run_cmd, on_line, **label_options):
            return await run_scheduler_cli(
                args, scheduler.data_dir, timeout_s=timeout_s, run_cmd=run_cmd,
                on_line=on_line,
                on_process_started=lambda process: _set_job_runtime_process(jid, process),
                on_process_ended=lambda: _set_job_runtime_process(jid, None),
                **label_options,
            )

        def progress(update: dict[str, object]) -> None:
            if update.get("phase") in {JOB_STATUS_DONE, JOB_STATUS_ERROR, JOB_STATUS_CANCELLED}:
                job.result = update
            job.progress = {
                key: value for key, value in update.items()
                if key in {"phase", "step_id", "source", "completed_steps", "total_steps", "steps"}
            }

        terminal = JOB_STATUS_ERROR
        try:
            if not maintenance and not await scheduler.begin(jid, quick=quick, slot=slot):
                job.detail = "Scheduler run or scheduled date already claimed."
                return
            job.result = await run_workflow(
                job_id=jid, settings=scheduler.settings, data_dir=scheduler.data_dir,
                slot=slot, quick=quick, runner=runner, progress=progress,
                locks=[_get_source_lock(key) for key in (("health",) if maintenance else _NIGHTLY_LOCKS)],
                clock=scheduler.clock, maintenance_repack=maintenance_repack,
                label_lock=(_get_source_lock("device-label")
                            if not maintenance and scheduler.settings.device_label_mode == "apply" else None),
            )
            terminal = JOB_STATUS_DONE if job.result.get("status") == "done" else JOB_STATUS_ERROR
            if terminal == JOB_STATUS_ERROR:
                job.detail = "One or more workflow steps failed; see step results."
        except asyncio.CancelledError:
            terminal = JOB_STATUS_CANCELLED
            raise
        except (SchedulerStateError, OSError, ValueError) as exc:
            job.detail = redact_sensitive_text(str(exc))[:512]
        finally:
            try:
                if not maintenance and not scheduler.error:
                    await scheduler.finish(jid, terminal, job.result)
            except SchedulerStateError as exc:
                if terminal != JOB_STATUS_CANCELLED:
                    terminal = JOB_STATUS_ERROR
                job.detail = str(exc)[:512]
            finally:
                if terminal == JOB_STATUS_CANCELLED or job.status == JOB_STATUS_CANCELLING:
                    _mark_job_cancelled(job)
                else:
                    job.status = terminal

    _job_registry[jid] = job
    if not maintenance:
        scheduler.admission_epoch += 1
    task = asyncio.create_task(worker())
    _job_runtime_registry[jid] = JobRuntime(jid, "", job.source, task)
    _job_id_by_task[task] = jid
    _background_tasks.add(task)
    task.add_done_callback(_on_background_task_done)
    return job


async def _scheduler_lifetime(app: aiohttp.web.Application):
    scheduler = app[TD_SCHEDULER_APP_KEY]

    async def dispatch(slot: datetime.datetime) -> None:
        if _start_workflow(scheduler, slot=slot.date()) is None:
            await scheduler.record_skip(slot.date(), "skipped-busy")

    async for _ in scheduler.lifetime(dispatch):
        yield


def _scheduler_json(
    payload: dict, status: int = 200, *, job: JobStatus | None = None,
) -> aiohttp.web.Response:
    headers = {"Cache-Control": "no-store"}
    if job is not None:
        headers["Location"] = f"/api/job/{job.job_id}"
    return aiohttp.web.json_response(payload, status=status, headers=headers)


async def _scheduler_boolean(
    request: aiohttp.web.Request, key: str, *, optional: bool = False,
) -> bool:
    try:
        payload = await request.json()
    except (ValueError, TypeError) as exc:
        raise ValueError("Malformed JSON body.") from exc
    if optional and payload == {}:
        return False
    if not isinstance(payload, dict) or set(payload) != {key} or type(payload[key]) is not bool:
        raise ValueError(f"JSON body must contain only a boolean {key} field.")
    return payload[key]


def _scheduler_status(scheduler: Scheduler) -> aiohttp.web.Response:
    local = scheduler.clock().astimezone(scheduler.zone)
    active = _active_workflow(scheduler, nightly_only=True)
    slot = scheduler.next_run
    reason = (
        "disabled" if not scheduler.settings.enabled else scheduler.error
        or ("paused" if scheduler.paused else None)
    )
    return _scheduler_json({
        "enabled": scheduler.settings.enabled,
        "paused": scheduler.paused,
        "timezone": getattr(local.tzinfo, "key", None) or os.environ.get("TZ") or local.tzname(),
        "utc_offset": local.strftime("%z"),
        "start_time": scheduler.settings.start_time.strftime("%H:%M"),
        "keep_days": scheduler.settings.keep_days,
        "next_run": slot.isoformat() if slot else None,
        "next_run_utc": slot.astimezone(datetime.timezone.utc).isoformat() if slot else None,
        "active_job_id": active.job_id if active else None,
        "mode": active.mode if active else None,
        "last_run": scheduler.state.last.to_json() if scheduler.state.last else None,
        "last_skip": scheduler.state.last_skip,
        "last_claimed_date": scheduler.state.claimed.isoformat() if scheduler.state.claimed else None,
        "reason": reason,
    })


async def handle_scheduler_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    scheduler = request.app[TD_SCHEDULER_APP_KEY]
    if request.method == "PATCH":
        try:
            paused = await _scheduler_boolean(request, "paused")
        except ValueError as exc:
            return _scheduler_json({"error": str(exc)}, 400)
        if not scheduler.settings.enabled or scheduler.error:
            return _scheduler_json({"error": scheduler.error or "Scheduler is disabled."}, 409)
        scheduler.set_paused(paused)
    return _scheduler_status(scheduler)


def _accept_workflow(job: JobStatus | None) -> aiohttp.web.Response:
    if job is None:
        return _scheduler_json({"error": "A scheduler or maintenance job is already active."}, 409)
    return _scheduler_json(
        {"job_id": job.job_id, "status": job.status, "mode": job.mode}, 202, job=job,
    )


async def handle_scheduler_run_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    try:
        quick = await _scheduler_boolean(request, "quick", optional=True)
    except ValueError as exc:
        return _scheduler_json({"error": str(exc)}, 400)
    scheduler = request.app[TD_SCHEDULER_APP_KEY]
    if not scheduler.settings.enabled or scheduler.error or scheduler.paused:
        reason = scheduler.error or ("Scheduler is paused." if scheduler.paused else "Scheduler is disabled.")
        return _scheduler_json({"error": reason}, 409)
    return _accept_workflow(_start_workflow(scheduler, quick=quick))


async def handle_health_purge_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    try:
        repack = await _scheduler_boolean(request, "repack")
    except ValueError as exc:
        return _scheduler_json({"error": str(exc)}, 400)
    return _accept_workflow(_start_workflow(
        request.app[TD_SCHEDULER_APP_KEY], maintenance_repack=repack,
    ))


def _validate_device_extaddr(raw_extaddr: object) -> str:
    """Validate and normalize a device resource path identifier."""
    try:
        return normalize_valid_extaddr(raw_extaddr)
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc


def _read_device_label_for_api(data_dir: Path, extaddr: str,
                               observed_eui: str | None = None, *, resolution=False) -> dict:
    """Read one label and translate map failures into HTTP responses."""
    map_path = data_file_path(EXTADDR_DEVICE_LABEL_MAP_FILENAME, data_dir)
    try:
        return read_device_label(map_path, extaddr, observed_eui=observed_eui, resolution=resolution)
    except (FileNotFoundError, ExtaddrNotFoundError) as exc:
        raise aiohttp.web.HTTPNotFound(reason="device label not found") from exc
    except (OSError, json.JSONDecodeError, ValueError, TypeError) as exc:
        logging.error("Failed to read static device-label map: %s", exc)
        raise aiohttp.web.HTTPInternalServerError(
            reason="invalid static device-label map"
        ) from exc


def _device_json_response(payload: dict, *, status: int = 200) -> aiohttp.web.Response:
    return aiohttp.web.json_response(
        payload,
        status=status,
        headers={"Cache-Control": "no-store"},
    )


async def handle_device_get_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """GET /api/device/{extAddress} — return the current static device label."""
    extaddr = _validate_device_extaddr(request.match_info.get("extAddress"))
    data_dir = request.app[TD_DATA_DIR_APP_KEY]
    try:
        eui = normalize_valid_eui(request.query["eui"]) if "eui" in request.query else None
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    return _device_json_response(
        _read_device_label_for_api(data_dir, extaddr, eui, resolution=request.query.get("resolution") == "1")
    )


async def handle_device_patch_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """PATCH /api/device/{extAddress} — update or insert one device label."""
    extaddr = _validate_device_extaddr(request.match_info.get("extAddress"))
    data_dir = request.app[TD_DATA_DIR_APP_KEY]

    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise aiohttp.web.HTTPBadRequest(reason="malformed JSON body") from exc
    if not isinstance(payload, dict):
        raise aiohttp.web.HTTPBadRequest(reason="JSON body must be an object")
    if "deviceLabel" not in payload or set(payload) - {"deviceLabel", "observedEui", "comment"}:
        raise aiohttp.web.HTTPBadRequest(
            reason="JSON body requires deviceLabel and accepts optional observedEui and comment"
        )
    try:
        device_label = normalize_valid_device_label(payload["deviceLabel"])
        if "comment" in payload:
            validate_device_label_comment(payload["comment"])
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    try:
        observed_eui = (
            normalize_valid_eui(payload["observedEui"]) if "observedEui" in payload else None
        )
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(
            reason=str(exc), content_type="application/json",
            text=json.dumps({"error": "Device label not saved: the selected record has an invalid EUI."}),
        ) from exc

    async with _get_source_lock("device-label"):
        action_args = [
            "device-label",
            "--update-extaddr",
            extaddr,
            "--device-label",
            device_label,
        ]
        if observed_eui is not None:
            action_args.extend(("--observed-eui", observed_eui))
        if "comment" in payload:
            action_args.append(f"--comment={payload['comment']}")
        output: list[bytes] = []
        try:
            exit_code = await run_td_cli(
                action_args, data_dir, timeout_s=30, on_stdout=output.append
            )
        except asyncio.TimeoutError as exc:
            raise aiohttp.web.HTTPBadGateway(
                reason="device label update timed out"
            ) from exc
        if exit_code != 0:
            raise aiohttp.web.HTTPBadGateway(
                reason=f"td_cli device label update failed (exit {exit_code})"
            )

    try:
        result = json.loads(b"".join(output))
        if not isinstance(result, dict):
            raise ValueError("update result must be an object")
        operation = result.pop("operation", None)
        if (
            operation not in {"inserted", "updated", "unchanged"}
            or result.get("extAddress") != extaddr
            or result.get("deviceLabel") != device_label
            or ("comment" in payload and result.get("comment", "") != payload["comment"])
            or (observed_eui is not None and result.get("euiOutcome") not in
                {"set", "unchanged", "skipped-owned-by", "skipped-different"})
        ):
            raise ValueError("unexpected label update result")
    except (ValueError, TypeError) as exc:
        logging.error("Invalid device-label update result: %s", exc)
        raise aiohttp.web.HTTPInternalServerError(
            reason="updated device label result was invalid"
        ) from exc
    return _device_json_response(result, status=201 if operation == "inserted" else 200)


async def handle_device_label_save_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    extaddr = _validate_device_extaddr(request.match_info.get("extAddress"))
    try:
        body = bytearray()
        async for chunk in request.content.iter_chunked(SAVE_LABEL_LIMIT + 1):
            body.extend(chunk)
            if len(body) > SAVE_LABEL_LIMIT:
                raise ValueError("label save request exceeds the size limit")
        if extaddr in ("0" * 16, "f" * 16):
            raise ValueError("extAddress must not be a placeholder")
        payload = validate_save_request(_label_json(body))
        input_data = json.dumps(payload, ensure_ascii=False).encode()
    except (ValueError, RecursionError) as exc:
        return _device_json_response({"error": str(exc), "commitState": "not-committed"}, status=400)

    def failed(message, status, state="commit-unknown"):
        return _device_json_response({"error": message, "commitState": state}, status=status)

    lock = _get_source_lock("device-label")
    try:
        async with asyncio.timeout(5):
            await lock.acquire()
    except TimeoutError:
        return failed("Device label map is busy.", 503, "not-committed")
    output: list[bytes] = []
    try:
        code = await run_td_cli(
            ["device-label", "--save-label", extaddr, "--json"],
            request.app[TD_DATA_DIR_APP_KEY], timeout_s=30, on_stdout=output.append,
            input_data=input_data,
        )
    except TimeoutError:
        return failed("Device label save timed out; reload before retrying.", 502)
    except OSError as exc:
        logging.error("Unable to invoke device-label save: %s", exc)
        return failed("Device label save could not be confirmed; reload before retrying.", 502)
    finally:
        lock.release()

    try:
        raw = b"".join(output)
        if len(raw) > SAVE_LABEL_RESULT_LIMIT + 1:
            raise ValueError("label save result exceeds the size limit")
        result = _label_json(raw)
        if (not isinstance(result, dict) or type(result.get("schemaVersion")) is not int
                or result.get("schemaVersion") != 1 or result.get("operation") != "save-label"
                or result.get("mode") != "manual" or result.get("extAddress") != extaddr):
            raise ValueError("unknown label save result")
        status, commit = result.get("status"), result.get("commitState")
        if code == 0 and status in ("inserted", "applied", "unchanged"):
            record = result.get("record")
            if (not isinstance(record, dict) or record.get("deviceLabel") != payload["deviceLabel"]
                    or not isinstance(record.get("previousExtAddresses"), list)
                    or normalize_valid_extaddr(record.get("extAddress")) != record["extAddress"]
                    or commit != ("not-committed" if status == "unchanged" else "committed")):
                raise ValueError("invalid saved record")
            return _device_json_response(result, status=201 if status == "inserted" else 200)
        if code == 5 and status in ("conflict", "confirmation-required") and commit == "not-committed":
            proposals = result.get("proposals", [])
            if not isinstance(proposals, list) or not isinstance(result.get("reason"), str):
                raise ValueError("invalid label proposal")
            for proposal in proposals:
                if not isinstance(proposal, dict):
                    raise ValueError("invalid label proposal")
                validate_save_request({"deviceLabel": payload["deviceLabel"], "confirmation": {
                    "action": proposal.get("action"), "revision": proposal.get("revision"),
                }})
                normalize_valid_extaddr(proposal.get("ownerExtAddress"))
                normalize_valid_device_label(proposal.get("ownerLabel"))
            if status == "confirmation-required" and not proposals:
                raise ValueError("missing label proposal")
            return _device_json_response(result, status=409)
        if status == "error" and commit == "not-committed":
            if code == 3:
                return failed("Device label map is busy.", 503, commit)
            if code == 2:
                return failed("Device label save request rejected.", 400, commit)
            if code == 4:
                return failed("Device label map write failed.", 502, commit)
        raise ValueError(f"invalid label save status for exit {code}")
    except (ValueError, RecursionError) as exc:
        logging.error("Invalid ownership-aware label save result: %s", exc)
        return failed("Label save result was invalid; reload before retrying.", 500)


def _health_json_response(payload: object, *, status: int = 200) -> aiohttp.web.Response:
    return aiohttp.web.json_response(
        payload, status=status, headers={"Cache-Control": "no-store"},
    )


def _health_page_value(raw: str | None, *, name: str, default: int) -> int:
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=f"{name} must be an integer") from exc
    maximum = MAX_PAGE_SIZE if name == "limit" else 1000000
    minimum = 1 if name == "limit" else 0
    if value < minimum or value > maximum:
        raise aiohttp.web.HTTPBadRequest(
            reason=f"{name} must be between {minimum} and {maximum}"
        )
    return value


def _health_table_page_value(raw: str | None) -> int:
    return _health_page_value(raw, name="limit", default=DEFAULT_TABLE_PAGE_SIZE)


async def _health_service_call(request: aiohttp.web.Request, method: str, **kwargs):
    data_dir = request.app[TD_DATA_DIR_APP_KEY]
    try:
        service = await asyncio.to_thread(TDHealthReadService, data_dir)
        return await asyncio.to_thread(getattr(service, method), **kwargs)
    except HealthUnavailableError as exc:
        raise aiohttp.web.HTTPServiceUnavailable(reason=str(exc)) from exc
    except HealthBusyError as exc:
        raise aiohttp.web.HTTPServiceUnavailable(
            reason=str(exc), headers={"Retry-After": "5"}
        ) from exc
    except HealthCorruptStoreError as exc:
        raise aiohttp.web.HTTPInternalServerError(reason=str(exc)) from exc
    except HealthEndpointUnavailableError as exc:
        raise aiohttp.web.HTTPNotFound(reason=str(exc)) from exc
    except json.JSONDecodeError as exc:
        raise aiohttp.web.HTTPInternalServerError(reason="Health store contains invalid JSON") from exc
    except HealthManifestError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise aiohttp.web.HTTPServiceUnavailable(reason="Health store is busy") from exc
        raise aiohttp.web.HTTPInternalServerError(reason="Health store read failed") from exc
    except sqlite3.DatabaseError as exc:
        raise aiohttp.web.HTTPInternalServerError(reason="Health store read failed") from exc


async def handle_health_comparisons_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    dataset_id = request.query.get("dataset")
    if not network_id or not dataset_id:
        raise aiohttp.web.HTTPBadRequest(reason="network and dataset are required")
    result = await _health_service_call(
        request, "comparisons", network_id=network_id, dataset_id=dataset_id,
        limit=_health_page_value(request.query.get("limit"), name="limit", default=DEFAULT_PAGE_SIZE),
        offset=_health_page_value(request.query.get("offset"), name="offset", default=0),
    )
    return _health_json_response(result)


async def handle_health_comparison_endpoints_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    dataset_id = request.query.get("dataset")
    side = request.query.get("side")
    if not network_id or not dataset_id or side not in ("before", "after"):
        raise aiohttp.web.HTTPBadRequest(
            reason="network, dataset, and side=before|after are required"
        )
    after_assessment_id = request.query.get("after")
    if side == "before" and not after_assessment_id:
        raise aiohttp.web.HTTPBadRequest(reason="after is required for the before side")
    if side == "after" and after_assessment_id:
        raise aiohttp.web.HTTPBadRequest(reason="after is only valid for the before side")
    result = await _health_service_call(
        request, "comparison_endpoints", network_id=network_id, dataset_id=dataset_id,
        side=side,
        limit=_health_page_value(request.query.get("limit"), name="limit", default=DEFAULT_PAGE_SIZE),
        offset=_health_page_value(request.query.get("offset"), name="offset", default=0),
        after_assessment_id=after_assessment_id,
        selected_assessment_id=request.query.get("selected"),
    )
    return _health_json_response(result)


async def handle_health_comparison_pair_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    dataset_id = request.query.get("dataset")
    before_assessment_id = request.query.get("before")
    after_assessment_id = request.query.get("after")
    if not all((network_id, dataset_id, before_assessment_id, after_assessment_id)):
        raise aiohttp.web.HTTPBadRequest(
            reason="network, dataset, before, and after are required"
        )
    from td_health_read import COMPARISON_RESULTS, COMPARISON_SCOPES, COMPARISON_SORTS

    scope = request.query.get("scope", "all")
    result_filter = request.query.get("result", "all")
    search = request.query.get("q", "")
    sort = request.query.get("sort", "subject")
    direction = request.query.get("direction", "ascending")
    if (scope not in ("all", *COMPARISON_SCOPES)
            or result_filter not in ("all", *COMPARISON_RESULTS)
            or len(search) > 120 or sort not in COMPARISON_SORTS
            or direction not in ("ascending", "descending")):
        raise aiohttp.web.HTTPBadRequest(reason="Invalid comparison filter or order")
    result = await _health_service_call(
        request, "comparison_pair", network_id=network_id, dataset_id=dataset_id,
        before_assessment_id=before_assessment_id, after_assessment_id=after_assessment_id,
        limit=_health_table_page_value(request.query.get("limit")),
        offset=_health_page_value(request.query.get("offset"), name="offset", default=0),
        scope=scope, result=result_filter, q=search, sort=sort,
        direction=direction,
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Assessment endpoint not found")
    return _health_json_response(result)


async def handle_health_roster_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    if not network_id:
        raise aiohttp.web.HTTPBadRequest(reason="network is required")
    from td_health_read import ROSTER_PRESENCE, ROSTER_SORTS, ROSTER_STATES

    presence = request.query.get("presence", "observed")
    roster_state = request.query.get("rosterState", "all")
    sort = request.query.get("sort", "label")
    direction = request.query.get("direction", "ascending")
    search = request.query.get("q", "")
    if (presence not in (*ROSTER_PRESENCE, "all") or
        roster_state not in (*ROSTER_STATES, "all") or sort not in ROSTER_SORTS or
        direction not in ("ascending", "descending") or len(search) > 120):
        raise aiohttp.web.HTTPBadRequest(reason="Invalid roster filter or sort")
    result = await _health_service_call(
        request, "roster", network_id=network_id,
        limit=_health_table_page_value(request.query.get("limit")),
        offset=_health_page_value(request.query.get("offset"), name="offset", default=0),
        assessment_id=request.query.get("assessment"), q=search, presence=presence,
        roster_state=roster_state, sort=sort, direction=direction,
    )
    return _health_json_response(result)


async def handle_health_roster_device_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    device_id = request.match_info.get("device_id", "")
    if not network_id or not device_id.startswith("extaddr:"):
        raise aiohttp.web.HTTPBadRequest(reason="network and canonical device ID are required")
    result = await _health_service_call(
        request, "roster_device", network_id=network_id, device_id=device_id,
        assessment_id=request.query.get("assessment"),
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Roster device not found")
    return _health_json_response(result)


async def handle_health_roster_device_patch_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    network_id = request.query.get("network")
    device_id = request.match_info.get("device_id", "")
    if not network_id or not device_id:
        raise aiohttp.web.HTTPBadRequest(reason="network and canonical device ID are required")
    if request.content_type != "application/json":
        raise aiohttp.web.HTTPUnsupportedMediaType(reason="Content-Type must be application/json")
    if request.content_length is not None and request.content_length > 16_384:
        raise aiohttp.web.HTTPRequestEntityTooLarge(
            max_size=16_384, actual_size=request.content_length,
        )
    body_parts = []
    body_size = 0
    async for chunk in request.content.iter_chunked(8192):
        body_size += len(chunk)
        if body_size > 16_384:
            raise aiohttp.web.HTTPRequestEntityTooLarge(
                max_size=16_384, actual_size=body_size,
            )
        body_parts.append(chunk)
    body = b"".join(body_parts)
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise aiohttp.web.HTTPBadRequest(reason="malformed JSON body") from exc
    if not isinstance(payload, dict):
        raise aiohttp.web.HTTPBadRequest(reason="JSON body must be an object")
    action = payload.get("action")
    if not isinstance(action, str) or action not in {
        "enroll", "mark-offline", "clear-offline", "retire", "unretire",
    }:
        raise aiohttp.web.HTTPBadRequest(reason="unsupported roster action")
    allowed = {"action", "requestId", "expectedRevision", "contextAssessmentId", "reason"}
    if action == "enroll":
        allowed.add("deviceLabel")
    if set(payload) - allowed or not {"action", "requestId", "expectedRevision"} <= set(payload):
        raise aiohttp.web.HTTPBadRequest(reason="JSON body has missing or unknown fields")
    request_id = payload["requestId"]
    try:
        if not isinstance(request_id, str) or str(uuid.UUID(request_id)) != request_id:
            raise ValueError
    except (ValueError, AttributeError) as exc:
        raise aiohttp.web.HTTPBadRequest(reason="requestId must be a UUID") from exc
    expected_revision = payload["expectedRevision"]
    if type(expected_revision) is not int or expected_revision < 0:
        raise aiohttp.web.HTTPBadRequest(reason="expectedRevision must be a non-negative integer")
    context_assessment_id = payload.get("contextAssessmentId")
    if context_assessment_id is not None and (
        not isinstance(context_assessment_id, str)
        or not context_assessment_id.startswith("assessment:")
        or len(context_assessment_id) > 200
    ):
        raise aiohttp.web.HTTPBadRequest(reason="contextAssessmentId is invalid")
    device_label = None
    if "deviceLabel" in payload:
        try:
            device_label = normalize_valid_device_label(payload["deviceLabel"])
        except (ValueError, TypeError) as exc:
            raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    reason = payload.get("reason")
    if reason is not None:
        if not isinstance(reason, str):
            raise aiohttp.web.HTTPBadRequest(reason="reason must be a string")
        reason = reason.strip()
        if len(reason) > 500 or any(
            unicodedata.category(char) == "Cc" for char in reason
        ):
            raise aiohttp.web.HTTPBadRequest(reason="reason is invalid or too long")
        reason = reason or None
    data_dir = request.app[TD_DATA_DIR_APP_KEY]
    database_path = data_dir / HOBAT_DATABASE_FILENAME
    if not database_path.is_file():
        raise aiohttp.web.HTTPServiceUnavailable(reason="Health store is not available")
    try:
        from td_health_roster_mutation import (
            RosterMutationConflictError,
            RosterMutationNotFoundError,
            apply_browser_roster_action,
        )
        from td_health_sqlite import (
            ReassessmentBaselineUnavailable, SCHEMA_VERSION, SQLiteHealthStore,
        )

        def mutate():
            store = SQLiteHealthStore(database_path)
            if store.store_capabilities()["schemaVersion"] < SCHEMA_VERSION:
                raise sqlite3.DatabaseError("Health store schema migration is incomplete")
            if store.store_capabilities()["schemaVersion"] < 6:
                raise sqlite3.DatabaseError("Health store lacks roster mutation support")
            return apply_browser_roster_action(
                store, network_id=network_id, device_id=device_id, action=action,
                request_id=request_id, expected_revision=expected_revision,
                context_assessment_id=context_assessment_id,
                device_label=device_label, reason=reason,
            )

        result, _ = await asyncio.to_thread(mutate)
    except RosterMutationConflictError as exc:
        reason = str(exc)
        if reason == "stale-revision":
            reason = "stale-revision: refetch roster detail and reconfirm the action"
        raise aiohttp.web.HTTPConflict(reason=reason) from exc
    except RosterMutationNotFoundError as exc:
        raise aiohttp.web.HTTPNotFound(reason=str(exc)) from exc
    except HealthStoreFutureSchemaError as exc:
        raise aiohttp.web.HTTPServiceUnavailable(reason=str(exc)) from exc
    except ReassessmentBaselineUnavailable as exc:
        raise aiohttp.web.HTTPConflict(reason=str(exc)) from exc
    except sqlite3.OperationalError as exc:
        if "locked" in str(exc).lower() or "busy" in str(exc).lower():
            raise aiohttp.web.HTTPServiceUnavailable(
                reason="Health store is busy", headers={"Retry-After": "5"},
            ) from exc
        raise aiohttp.web.HTTPInternalServerError(reason="Health store mutation failed") from exc
    except sqlite3.DatabaseError as exc:
        raise aiohttp.web.HTTPInternalServerError(reason="Health store mutation failed") from exc
    except ValueError as exc:
        raise aiohttp.web.HTTPBadRequest(reason=str(exc)) from exc
    return _health_json_response(
        result, status=201 if action == "enroll" and result["changed"] else 200,
    )


async def handle_health_comparison_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    comparison_id = request.match_info.get("comparison_id", "")
    if not comparison_id.startswith("comparison:"):
        raise aiohttp.web.HTTPBadRequest(reason="invalid comparison ID")
    from td_health_read import COMPARISON_RESULTS, COMPARISON_SCOPES, COMPARISON_SORTS

    scope = request.query.get("scope", "all")
    result_filter = request.query.get("result", "all")
    search = request.query.get("q", "")
    sort = request.query.get("sort", "subject")
    direction = request.query.get("direction", "ascending")
    if (scope not in ("all", *COMPARISON_SCOPES)
            or result_filter not in ("all", *COMPARISON_RESULTS)
            or len(search) > 120 or sort not in COMPARISON_SORTS
            or direction not in ("ascending", "descending")):
        raise aiohttp.web.HTTPBadRequest(reason="Invalid comparison filter or order")
    result = await _health_service_call(
        request, "comparison", comparison_id=comparison_id,
        limit=_health_table_page_value(request.query.get("limit")),
        offset=_health_page_value(request.query.get("offset"), name="offset", default=0),
        scope=scope, result=result_filter, q=search, sort=sort,
        direction=direction,
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Comparison not found")
    return _health_json_response(result)


async def handle_health_summary_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    dataset_id = request.query.get("dataset")
    if not dataset_id:
        raise aiohttp.web.HTTPBadRequest(reason="dataset is required")
    result = await _health_service_call(
        request,
        "assessment",
        dataset_id=dataset_id,
        network_id=request.query.get("network"),
        assessment_id=request.query.get("assessment"),
        grouped=True,
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Health assessment not found")
    return _health_json_response(result)


async def handle_health_findings_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    assessment_id = request.query.get("assessment")
    if not assessment_id:
        raise aiohttp.web.HTTPBadRequest(reason="assessment is required")
    status = request.query.get("status")
    if status is not None and status not in {"strong", "moderate", "poor", "unknown"}:
        raise aiohttp.web.HTTPBadRequest(reason="invalid status")
    scope = request.query.get("scope")
    if scope is not None and scope not in {"network", "device", "relationship"}:
        raise aiohttp.web.HTTPBadRequest(reason="invalid scope")
    device_id = request.query.get("device")
    if device_id is not None and not device_id.startswith("extaddr:"):
        raise aiohttp.web.HTTPBadRequest(reason="device must be a canonical extaddr identity")
    limit = _health_page_value(request.query.get("limit"), name="limit", default=MAX_PAGE_SIZE)
    offset = _health_page_value(request.query.get("offset"), name="offset", default=0)
    grouped = request.query.get("grouped", "true").lower() != "false"
    result = await _health_service_call(
        request,
        "assessment",
        assessment_id=assessment_id,
        grouped=grouped,
        status=status,
        scope=scope,
        device_id=device_id,
        limit=limit,
        offset=offset,
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Health assessment not found")
    return _health_json_response(result)


async def handle_health_device_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    assessment_id = request.query.get("assessment")
    if not assessment_id:
        raise aiohttp.web.HTTPBadRequest(reason="assessment is required")
    device_id = request.match_info.get("device_id", "")
    if not device_id.startswith("extaddr:"):
        raise aiohttp.web.HTTPBadRequest(reason="device_id must be canonical extaddr identity")
    result = await _health_service_call(
        request, "device", assessment_id=assessment_id, device_id=device_id
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Device assessment not found")
    return _health_json_response(result)


async def handle_health_observations_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    limit = _health_page_value(
        request.query.get("limit"), name="limit", default=DEFAULT_PAGE_SIZE
    )
    offset = _health_page_value(
        request.query.get("offset"), name="offset", default=0
    )
    result = await _health_service_call(
        request,
        "observations",
        network_id=request.query.get("network"),
        limit=limit,
        offset=offset,
    )
    return _health_json_response(result)


async def handle_health_latest_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    result = await _health_service_call(
        request,
        "assessment",
        dataset_id=request.query.get("dataset"),
        network_id=request.query.get("network"),
        assessment_id=None,
        grouped=True,
    )
    if result is None:
        raise aiohttp.web.HTTPNotFound(reason="Health assessment not found")
    return _health_json_response(result)


async def handle_health_capabilities_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    return _health_json_response(
        await _health_service_call(request, "capabilities")
    )


async def handle_health_process_dataset_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    """POST a bounded, cache-only health processing task for one dataset."""
    try:
        payload = await request.json()
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise aiohttp.web.HTTPBadRequest(reason="malformed JSON body") from exc
    if not isinstance(payload, dict) or set(payload) != {"dataset"}:
        raise aiohttp.web.HTTPBadRequest(reason="JSON body must contain only dataset")
    dataset_id = payload.get("dataset")
    if not isinstance(dataset_id, str) or not dataset_id:
        raise aiohttp.web.HTTPBadRequest(reason="dataset must be a non-empty string")
    if dataset_id not in load_health_manifest().datasets:
        raise aiohttp.web.HTTPBadRequest(reason="dataset is not health eligible")
    scheduler = request.app.get(TD_SCHEDULER_APP_KEY)
    if _refresh_blocked(scheduler):
        return _nightly_conflict()
    epoch = scheduler.admission_epoch if scheduler else None

    existing_job_id = _health_job_id_by_dataset.get(dataset_id)
    existing_job = _job_registry.get(existing_job_id) if existing_job_id else None
    if existing_job is not None and existing_job.status in {
        JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING,
    }:
        job = existing_job
    else:
        job_id = str(uuid.uuid4())
        job = JobStatus(
            job_id=job_id,
            filename="",
            status=JOB_STATUS_RUNNING,
            kind="health",
            source="health",
            task="health-process-dataset",
            dataset=dataset_id,
        )
        _job_registry[job_id] = job
        _health_job_id_by_dataset[dataset_id] = job_id

        async def _run_health_job(
            jid: str = job_id,
            dataset: str = dataset_id,
            ddir: Path = request.app[TD_DATA_DIR_APP_KEY],
        ) -> None:
            try:
                async with _get_source_lock("health"):
                    current_job = _job_registry.get(jid)
                    if current_job is None:
                        return
                    if current_job.status == JOB_STATUS_CANCELLING:
                        _mark_job_cancelled(current_job)
                        return
                    if _refresh_blocked(scheduler, epoch):
                        current_job.status = JOB_STATUS_ERROR
                        current_job.detail = _NIGHTLY_REFRESH_CONFLICT
                        return
                    exit_code, stdout, _stderr, _elapsed = await run_device_action_cli(
                        ["health", "process-dataset", "--dataset", dataset, "--allow-partial", "--json"],
                        ddir,
                        timeout_s=60,
                        output_limit_bytes=_HEALTH_PROCESS_OUTPUT_LIMIT_BYTES,
                        on_process_started=lambda process: _set_job_runtime_process(jid, process),
                        on_process_ended=lambda: _set_job_runtime_process(jid, None),
                    )
                    current_job = _job_registry.get(jid)
                    if current_job is None:
                        return
                    if current_job.status == JOB_STATUS_CANCELLING:
                        _mark_job_cancelled(current_job)
                    elif exit_code == 0:
                        result = json.loads(stdout.decode("utf-8"))
                        if not isinstance(result, dict):
                            raise ValueError("health command returned an invalid result")
                        current_job.result = {
                            "assessmentCreated": bool(result.get("assessmentCreated")),
                            "observationCreated": bool(result.get("observationCreated")),
                        }
                        current_job.status = JOB_STATUS_DONE
                    else:
                        current_job.status = JOB_STATUS_ERROR
                        current_job.detail = f"td_cli exit code {exit_code}"
            except asyncio.CancelledError:
                current_job = _job_registry.get(jid)
                if current_job is not None:
                    _mark_job_cancelled(current_job)
                raise
            except Exception as exc:
                current_job = _job_registry.get(jid)
                if current_job is not None:
                    current_job.status = JOB_STATUS_ERROR
                    current_job.detail = f"{type(exc).__name__}: {exc}"[:512]
            finally:
                _release_health_job_index(dataset, jid)

        task = asyncio.create_task(_run_health_job())
        _job_runtime_registry[job_id] = JobRuntime(
            job_id=job_id, filename="", source="health", task=task,
        )
        _job_id_by_task[task] = job_id
        _background_tasks.add(task)
        task.add_done_callback(_on_background_task_done)

    return aiohttp.web.json_response(
        _build_job_poll_body(job) | {"job_id": job.job_id},
        status=202,
        headers={"Location": f"/api/job/{job.job_id}", "Cache-Control": "no-store"},
    )


async def handle_capabilities_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    service = request.app.get(TD_SOURCE_CAPABILITIES_APP_KEY)
    if service is None:
        service = SourceCapabilityService()
        request.app[TD_SOURCE_CAPABILITIES_APP_KEY] = service
    scheduler = request.app.get(TD_SCHEDULER_APP_KEY)
    if scheduler is None:
        return _health_json_response(await service.capabilities(request.app[TD_DATA_DIR_APP_KEY]))
    epoch = scheduler.admission_epoch
    return _health_json_response(await service.capabilities(
        request.app[TD_DATA_DIR_APP_KEY], can_probe=lambda: not _refresh_blocked(scheduler, epoch),
    ))


async def handle_catalog_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    return aiohttp.web.json_response(
        request.app[TD_CATALOG_APP_KEY], headers={"Cache-Control": "no-store"}
    )


# ---------------------------------------------------------------------------
# R1c — pure file-read / response builder (no asyncio, no shared state)
# ---------------------------------------------------------------------------

def _etag_matches(etag: str, header: str) -> bool:
    """Weak ETag comparison for If-None-Match (RFC 9110 §8.8.3).

    Returns True if *etag* (bare, unquoted strong ETag value) matches any
    token in the comma-separated *header* string using weak comparison:
    the ``W/`` prefix and surrounding quotes are stripped before comparing.
    A wildcard ``*`` always matches.
    """
    header = header.strip()
    if header == "*":
        return True
    for token in header.split(","):
        token = token.strip()
        if token.startswith("W/"):
            token = token[2:]
        if token.startswith('"') and token.endswith('"'):
            token = token[1:-1]
        if token == etag:
            return True
    return False


def _read_thread_watch_response_file(
    file_path: Path,
    pair: ThreadWatchVerifiedPair | None,
) -> tuple[bytes, float, str] | None:
    filename = _THREAD_WATCH_CANONICAL_FILENAMES.get(file_path.name.lower())
    if filename is None:
        return None
    try:
        if pair is None:
            pair = read_thread_watch_pair(file_path.with_name(THREAD_WATCH_DEVICES_FILENAME))
    except ThreadWatchCacheError as exc:
        logging.error(
            "Refusing invalid Thread Watch cache pair: %s", exc.reason
        )
        raise _thread_watch_cache_conflict(exc) from exc
    if filename == THREAD_WATCH_DEVICES_FILENAME:
        return pair.snapshot, pair.publication_mtime, pair.snapshot_digest
    return pair.companion, pair.companion_mtime, pair.companion_digest


def _build_file_response(
    file_path: Path,
    file_action: "FileAction",
    request: aiohttp.web.Request | None = None,
    *,
    thread_watch_pair: ThreadWatchVerifiedPair | None = None,
) -> aiohttp.web.Response:
    """Read *file_path* from disk and return a Response with cache headers.

    Checks ``If-None-Match`` and ``If-Modified-Since`` request headers and
    returns ``304 Not Modified`` when the cached copy is still valid,
    avoiding retransmission of unchanged data files.
    Raises ``HTTPInternalServerError`` on OS failure.
    """
    unified = _unified_entry_for_file(file_path.name)
    verified_payload = None
    materialization_state = None
    try:
        thread_watch_response = _read_thread_watch_response_file(file_path, thread_watch_pair)
        if thread_watch_response is not None:
            verified_payload, file_mtime, etag = thread_watch_response
        elif unified is not None:
            artifact, report = read_generation_artifact(file_path.parent, unified, file_path.name)
            verified_payload = artifact.content
            materialization_state = report["materializationState"]
            file_mtime = artifact.mtime_ns / 1_000_000_000
            etag = artifact.digest
        else:
            st = file_path.stat()
            file_mtime = st.st_mtime
            etag = f"{st.st_mtime_ns:x}-{st.st_size:x}"
    except UnifiedDatasetError as exc:
        logging.error("Refusing uncommitted Unified data: %s", exc)
        raise aiohttp.web.HTTPConflict(reason=str(exc)) from exc
    except OSError as exc:
        logging.error("Failed to stat %s: %s", file_path, exc)
        raise aiohttp.web.HTTPInternalServerError()

    cache_headers = build_cache_response_headers(
        file_action.max_age_s, file_mtime)
    cache_headers["ETag"] = f'"{etag}"'
    if materialization_state is not None:
        cache_headers["X-TD-Materialization-State"] = materialization_state

    # Conditional GET — If-None-Match takes precedence over If-Modified-Since
    # per RFC 9110 §13.1.2 and §13.1.3.
    if request is not None:
        ifnonematch = request.headers.get("If-None-Match")
        if ifnonematch is not None:
            if _etag_matches(etag, ifnonematch):
                return aiohttp.web.Response(status=304, headers=cache_headers)
        else:
            ifsince = request.headers.get("If-Modified-Since")
            if ifsince:
                try:
                    modsince_ts = email.utils.parsedate_to_datetime(
                        ifsince).timestamp()
                    if file_mtime <= modsince_ts:
                        return aiohttp.web.Response(status=304, headers=cache_headers)
                except Exception:
                    pass  # malformed header; fall through to serve the full response

    try:
        payload = verified_payload if verified_payload is not None else file_path.read_bytes()
    except OSError as exc:
        logging.error("Failed to read %s: %s", file_path, exc)
        raise aiohttp.web.HTTPInternalServerError()

    suffix = file_path.suffix.lower()
    content_type = "application/json" if suffix == ".json" else "application/octet-stream"

    return aiohttp.web.Response(
        body=payload,
        content_type=content_type,
        headers=cache_headers,
    )


async def handle_job_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """GET /api/job/{job_id} — poll the status of a long-running td_cli job."""
    job_id = request.match_info["job_id"]
    job = _job_registry.get(job_id)
    if job is None:
        raise aiohttp.web.HTTPNotFound(reason=f"Unknown job: {job_id}")

    body = _build_job_poll_body(job)
    if job.filename and job.status in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}:
        data_dir = request.app.get(TD_DATA_DIR_APP_KEY)
        if isinstance(data_dir, Path):
            body.update(_build_checkpoint_poll_metadata(job.filename, data_dir))

    return aiohttp.web.Response(
        content_type="application/json",
        text=json.dumps(body),
        headers={"Cache-Control": "no-store"} if job.task else None,
    )


def _cancel_generic_job(job_id: str) -> str:
    job = _job_registry.get(job_id)
    if job is None:
        return "not-found"
    if not _is_cancellable_job_status(job.status) and job.status != JOB_STATUS_CANCELLING:
        return "already-terminal"

    runtime = _job_runtime_registry.get(job_id)
    if runtime is None or runtime.task.done():
        _mark_job_cancelled(job)
        if job.dataset:
            _release_health_job_index(job.dataset, job_id)
        return JOB_STATUS_CANCELLED
    if job.status == JOB_STATUS_CANCELLING:
        return JOB_STATUS_CANCELLING

    job.status = JOB_STATUS_CANCELLING
    if not job.detail:
        job.detail = _JOB_CANCEL_GRACE_DETAIL
    runtime.task.cancel()
    return JOB_STATUS_CANCELLING


async def handle_job_cancel_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """DELETE /api/job/{job_id} — request cancellation of a long-running job."""
    job_id = request.match_info["job_id"]
    job = _job_registry.get(job_id)
    if job is None:
        raise aiohttp.web.HTTPNotFound(reason=f"Unknown job: {job_id}")

    outcome = _cancel_generic_job(job_id)
    if outcome == JOB_STATUS_CANCELLING:
        body = _build_job_poll_body(job) | {"job_id": job_id, "detail": job.detail}
        if job.filename:
            body["filename"] = job.filename
        return aiohttp.web.Response(
            status=202,
            content_type="application/json",
            text=json.dumps(body),
            headers={"Cache-Control": "no-store"} if job.task else None,
        )

    if outcome == "already-terminal":
        body = _build_job_poll_body(job) | {
            "job_id": job_id,
            "detail": job.detail,
            "error": "Job is not cancellable in its current state.",
        }
        if job.filename:
            body["filename"] = job.filename
        logging.warning("Cancellation requested for non-cancellable job %s: %s",
                        job_id, body["error"])
        return aiohttp.web.Response(
            status=409,
            content_type="application/json",
            text=json.dumps(body),
            headers={"Cache-Control": "no-store"} if job.task else None,
        )

    body = _build_job_poll_body(job) | {"job_id": job_id, "detail": job.detail}
    if job.filename:
        body["filename"] = job.filename
    return aiohttp.web.Response(
        status=202,
        content_type="application/json",
        text=json.dumps(body),
        headers={"Cache-Control": "no-store"} if job.task else None,
    )


def _job_created_at_iso(created_at: float) -> str:
    return datetime.datetime.fromtimestamp(
        created_at, datetime.timezone.utc
    ).isoformat().replace("+00:00", "Z")


def _project_pending_jobs(now: float | None = None) -> list[dict[str, object]]:
    observed_at = time.time() if now is None else now
    projected: list[tuple[float, str, dict[str, object]]] = []
    for job in _job_registry.values():
        if job.status not in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}:
            continue
        item: dict[str, object] = {
            "jobId": job.job_id,
            "kind": job.kind,
            "status": job.status,
            "source": job.source,
            "createdAt": _job_created_at_iso(job.created_at),
            "elapsedSeconds": max(0, int(observed_at - job.created_at)),
            "cancellable": job.status == JOB_STATUS_RUNNING,
            "cancelUrl": f"/api/job/{job.job_id}",
        }
        for key, value in {
            "task": job.task,
            "filename": job.filename or None,
            "dataset": job.dataset,
        }.items():
            if value is not None:
                item[key] = value
        if job.progress is not None:
            item.update(progress=job.progress, mode=job.mode)
        projected.append((job.created_at, job.job_id, item))

    for job in _device_action_job_registry.values():
        if job.status not in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}:
            continue
        item = {
            "jobId": job.job_id,
            "kind": "device-action",
            "status": job.status,
            "source": job.request.source,
            "action": job.request.action,
            "createdAt": _job_created_at_iso(job.created_at),
            "elapsedSeconds": max(0, int(observed_at - job.created_at)),
            "cancellable": job.status == JOB_STATUS_RUNNING,
            "cancelUrl": f"/api/device-action-jobs/{job.job_id}",
        }
        projected.append((job.created_at, job.job_id, item))

    projected.sort(key=lambda entry: (entry[0], entry[1]))
    return [item for _, _, item in projected[:_JOB_LIST_LIMIT]]


async def handle_jobs_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    now = time.time()
    return aiohttp.web.json_response(
        {
            "observedAt": _job_created_at_iso(now),
            "jobs": _project_pending_jobs(now),
        },
        headers={"Cache-Control": "no-store"},
    )


def _device_action_response(
    payload: dict[str, object], status: int = 200
) -> aiohttp.web.Response:
    return aiohttp.web.json_response(
        payload,
        status=status,
        headers={"Cache-Control": "no-store"},
    )


def _iter_cached_records(value: object):
    if isinstance(value, dict):
        yield value
        for nested in value.values():
            yield from _iter_cached_records(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from _iter_cached_records(nested)


def _load_action_device_records(
    action_request: DeviceActionRequest,
    data_dir: Path,
) -> list[tuple[str, dict[str, object]]]:
    matches: list[tuple[str, dict[str, object]]] = []
    for filename in action_request.dataset_files:
        if not _safe_filename(filename) or get_file_action(filename) is None:
            raise DeviceActionError(f"dataset file is not allowlisted: {filename}")
        path = data_dir / filename
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise DeviceActionError(f"dataset file is unavailable: {filename}") from exc
        except (OSError, json.JSONDecodeError) as exc:
            raise DeviceActionError(f"dataset file is unreadable: {filename}") from exc
        for record in _iter_cached_records(payload):
            if action_request.device_id in record_device_ids(record):
                matches.append((filename, record))
    if not matches:
        raise DeviceActionError("device identity was not found in cached dataset files")
    return matches


def _validate_action_records(
    action_request: DeviceActionRequest,
    records: list[tuple[str, dict[str, object]]],
) -> None:
    source_prefixes = {
        "otbr-cli": "td-otbr-cli-",
        "otbr-restapi": "td-otbr-restapi-",
        "ha-matter-ws": "td-ha-matter-ws-",
        "mdns": "td-mdns-",
        "eve": "td-eve-",
    }
    if action_request.source != "multi-source":
        prefix = source_prefixes.get(action_request.source)
        source_matches = prefix is None or any(
            filename.startswith(prefix) for filename in action_request.dataset_files
        )
        if action_request.source == "eve":
            source_matches = source_matches or any(
                filename.endswith(".evethreadlayout")
                for filename in action_request.dataset_files
            )
        if action_request.source == "thread-tools":
            source_matches = (
                THREAD_TOOLS_DIAGNOSTICS_FILENAME in action_request.dataset_files
            )
        if action_request.source == "system":
            source_matches = (
                EXTADDR_DEVICE_LABEL_MAP_FILENAME in action_request.dataset_files
            )
        if not source_matches:
            raise DeviceActionError("dataset files do not match the selected source")

    native_prefix = None
    if action_request.action.startswith("otbr-cli-"):
        native_prefix = "td-otbr-cli-"
    elif action_request.action.startswith("ha-matter-ws-"):
        native_prefix = "td-ha-matter-ws-"

    def provenance(record: dict[str, object]) -> list[str]:
        value = record.get("_source_files")
        return [str(item) for item in value] if isinstance(value, list) else []

    if action_request.action == "system-ping":
        has_native_evidence = any(
            filename.startswith(("td-otbr-cli-", "td-ha-matter-ws-"))
            or any(
                item.startswith(("td-otbr-cli-", "td-ha-matter-ws-"))
                for item in provenance(record)
            )
            for filename, record in records
        )
        if has_native_evidence:
            raise DeviceActionError("system ping cannot replace a native source action")

    errors: list[str] = []
    for filename, record in records:
        if native_prefix is not None and not (
            filename.startswith(native_prefix)
            or any(item.startswith(native_prefix) for item in provenance(record))
        ):
            continue
        try:
            validate_request_against_record(action_request, record)
            return
        except DeviceActionError as exc:
            errors.append(str(exc))
    detail = errors[0] if errors else "device action does not match cached record"
    raise DeviceActionError(detail)


def _action_job_body(job: DeviceActionJobStatus) -> dict[str, object]:
    body: dict[str, object] = {
        "job_id": job.job_id,
        "invocationId": job.invocation_id,
        "status": job.status,
        "action": job.request.action,
    }
    if job.result is not None:
        body["result"] = job.result
    if job.detail:
        body["detail"] = job.detail
    return body


def _set_device_action_process(
    job_id: str,
    process: "asyncio.subprocess.Process | None",
) -> None:
    runtime = _device_action_runtime_registry.get(job_id)
    if runtime is not None:
        runtime.process = process


def _on_device_action_task_done(task: "asyncio.Task[None]") -> None:
    _device_action_background_tasks.discard(task)
    job_id = _device_action_job_id_by_task.pop(task, None)
    if job_id is not None:
        job = _device_action_job_registry.get(job_id)
        if job is not None and task.cancelled():
            _mark_device_action_job_cancelled(job)
        _device_action_runtime_registry.pop(job_id, None)
    if not task.cancelled():
        error = task.exception()
        if error is not None:
            logging.error("Device action task failed: %s", error, exc_info=error)


async def handle_device_actions_capabilities_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    enabled = request.app.get(TD_DEVICE_ACTIONS_ENABLED_APP_KEY, False)
    reset_enabled = request.app.get(TD_DEVICE_RESET_ENABLED_APP_KEY, False)
    actions = []
    if enabled:
        actions = ["otbr-cli-ping", "ha-matter-ws-ping", "system-ping"]
        if reset_enabled:
            actions.append("otbr-cli-reset-counters")
    return _device_action_response(
        {
            "enabled": enabled,
            "resetEnabled": enabled and reset_enabled,
            "actions": actions,
        }
    )


async def handle_device_actions_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    scheduler = request.app.get(TD_SCHEDULER_APP_KEY)
    if _refresh_blocked(scheduler):
        return _nightly_conflict()
    if not request.app.get(TD_DEVICE_ACTIONS_ENABLED_APP_KEY, False):
        return _device_action_response(
            {"error": "Active device diagnostics are disabled."}, 403
        )
    try:
        payload = await request.json()
        action_request = parse_device_action_request(payload)
        if (
            action_request.action == ACTION_OTBR_RESET
            and not request.app.get(TD_DEVICE_RESET_ENABLED_APP_KEY, False)
        ):
            return _device_action_response(
                {"error": "Reset Counters is disabled."}, 403
            )
        data_dir = request.app[TD_DATA_DIR_APP_KEY]
        records = _load_action_device_records(action_request, data_dir)
        _validate_action_records(action_request, records)
    except (json.JSONDecodeError, DeviceActionError) as exc:
        return _device_action_response({"error": str(exc)}, 400)
    if _refresh_blocked(scheduler):
        return _nightly_conflict()
    epoch = scheduler.admission_epoch if scheduler else None

    job_id = str(uuid.uuid4())
    invocation_id_value = payload.get("invocationId")
    invocation_id = (
        invocation_id_value
        if isinstance(invocation_id_value, str) and invocation_id_value
        else str(uuid.uuid4())
    )
    job = DeviceActionJobStatus(
        job_id=job_id,
        invocation_id=invocation_id,
        request=action_request,
        status=JOB_STATUS_RUNNING,
    )
    _device_action_job_registry[job_id] = job
    action_args = build_device_action_cli_args(action_request)

    async def _run_action() -> None:
        try:
            async with _get_source_lock(action_args[0]):
                current = _device_action_job_registry.get(job_id)
                if current is None:
                    return
                if current.status == JOB_STATUS_CANCELLING:
                    _mark_device_action_job_cancelled(current)
                    return
                if _refresh_blocked(scheduler, epoch):
                    current.status = JOB_STATUS_ERROR
                    current.detail = _NIGHTLY_REFRESH_CONFLICT
                    return
                try:
                    exit_code, stdout, stderr, duration = await run_device_action_cli(
                        action_args,
                        data_dir,
                        timeout_s=action_request.deadline_seconds,
                        on_process_started=lambda process: _set_device_action_process(
                            job_id, process
                        ),
                        on_process_ended=lambda: _set_device_action_process(job_id, None),
                    )
                except asyncio.TimeoutError:
                    current.status = JOB_STATUS_ERROR
                    current.result = {
                        "action": action_request.action,
                        "targetKind": (
                            "matter-node"
                            if action_request.node_id is not None
                            else action_request.family
                        ),
                        "target": (
                            action_request.node_id
                            if action_request.node_id is not None
                            else action_request.target
                        ),
                        "status": "deadline-exceeded",
                    }
                    return
                try:
                    cli_payload = json.loads(stdout.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                    raise DeviceActionError(
                        "device action returned invalid JSON"
                    ) from exc
                if not isinstance(cli_payload, dict):
                    raise DeviceActionError("device action returned an invalid result")
                current.result = normalize_action_result(
                    action_request,
                    cli_payload,
                    exit_code=exit_code,
                    duration_seconds=duration,
                )
                current.status = JOB_STATUS_DONE
                if exit_code != 0:
                    current.detail = f"device action exited with code {exit_code}"
        except asyncio.CancelledError:
            current = _device_action_job_registry.get(job_id)
            if current is not None:
                _mark_device_action_job_cancelled(current)
            raise
        except Exception as exc:
            current = _device_action_job_registry.get(job_id)
            if current is not None:
                current.status = JOB_STATUS_ERROR
                current.detail = f"{type(exc).__name__}: {exc}"[:512]

    task = asyncio.create_task(_run_action())
    _device_action_runtime_registry[job_id] = DeviceActionJobRuntime(
        job_id=job_id,
        source=action_args[0],
        task=task,
    )
    _device_action_job_id_by_task[task] = job_id
    _device_action_background_tasks.add(task)
    task.add_done_callback(_on_device_action_task_done)
    response = _device_action_response(_action_job_body(job), 202)
    response.headers["Location"] = f"/api/device-action-jobs/{job_id}"
    return response


async def handle_device_action_job_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    job_id = request.match_info["job_id"]
    job = _device_action_job_registry.get(job_id)
    if job is None:
        return _device_action_response(
            {"error": f"Unknown action job: {job_id}"}, 404
        )
    return _device_action_response(_action_job_body(job))


def _cancel_device_action_job(job_id: str) -> str:
    job = _device_action_job_registry.get(job_id)
    if job is None:
        return "not-found"
    if not _is_cancellable_job_status(job.status) and job.status != JOB_STATUS_CANCELLING:
        return "already-terminal"

    runtime = _device_action_runtime_registry.get(job_id)
    if runtime is None or runtime.task.done():
        _mark_device_action_job_cancelled(job)
        return JOB_STATUS_CANCELLED
    if job.status == JOB_STATUS_CANCELLING:
        return JOB_STATUS_CANCELLING

    job.status = JOB_STATUS_CANCELLING
    if not job.detail:
        job.detail = _JOB_CANCEL_GRACE_DETAIL
    runtime.task.cancel()
    return JOB_STATUS_CANCELLING


async def handle_device_action_job_cancel_api(
    request: aiohttp.web.Request,
) -> aiohttp.web.Response:
    job_id = request.match_info["job_id"]
    job = _device_action_job_registry.get(job_id)
    if job is None:
        return _device_action_response(
            {"error": f"Unknown action job: {job_id}"}, 404
        )
    outcome = _cancel_device_action_job(job_id)
    if outcome == JOB_STATUS_CANCELLING:
        return _device_action_response(_action_job_body(job), 202)
    if outcome == "already-terminal":
        body = _action_job_body(job)
        body["error"] = "Action job is not cancellable in its current state."
        return _device_action_response(body, 409)

    return _device_action_response(_action_job_body(job), 202)


async def handle_jobs_cancel_api(request: aiohttp.web.Request) -> aiohttp.web.Response:
    pending = [
        (job.created_at, job.job_id, "generic")
        for job in _job_registry.values()
        if job.status in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}
    ]
    pending.extend(
        (job.created_at, job.job_id, "device-action")
        for job in _device_action_job_registry.values()
        if job.status in {JOB_STATUS_RUNNING, JOB_STATUS_CANCELLING}
    )
    pending.sort(key=lambda entry: (entry[0], entry[1]))
    results = []
    for _, job_id, kind in pending[:_JOB_LIST_LIMIT]:
        outcome = (
            _cancel_generic_job(job_id)
            if kind == "generic"
            else _cancel_device_action_job(job_id)
        )
        results.append({"jobId": job_id, "status": outcome})
    return aiohttp.web.json_response(
        {"requested": len(results), "jobs": results},
        status=202,
        headers={"Cache-Control": "no-store"},
    )


async def handle_root(request: aiohttp.web.Request) -> aiohttp.web.Response:
    """Redirect / to /tdash.html."""
    raise aiohttp.web.HTTPFound("/tdash.html")


async def _set_static_cache_headers(
    request: aiohttp.web.Request,
    response: aiohttp.web.StreamResponse,
) -> None:
    """Add Cache-Control: no-cache to static asset responses.

    Skips /api/ routes (which set their own Cache-Control via
    build_cache_response_headers) and any response that already carries a
    Cache-Control header.  Because aiohttp's FileResponse always emits ETag
    and Last-Modified, no-cache causes browsers to revalidate with a
    conditional GET (If-None-Match / If-Modified-Since) and receive a 304
    when the file is unchanged — correct behaviour without wasted bandwidth.
    """
    if request.path.startswith("/api/"):
        return
    if "Cache-Control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"


# ---------------------------------------------------------------------------
# End 
# ---------------------------------------------------------------------------


def _non_negative_int(value: str) -> int:
    """argparse type: parse a non-negative integer."""
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"invalid int value: {value!r}"
        ) from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError(
            f"value must be >= 0, got {value!r}"
        )
    return parsed


def _parse_optional_env_bool(
    name: str,
    parser: argparse.ArgumentParser,
) -> bool | None:
    """Return an optional normalized boolean or fail startup for invalid input."""
    raw_value = os.environ.get(name)
    if raw_value is None:
        return None
    normalized_value = raw_value.strip().lower()
    if not normalized_value:
        return None
    if normalized_value in _TRUE_ENV_VALUES:
        return True
    if normalized_value in _FALSE_ENV_VALUES:
        return False
    parser.error(
        f"Invalid {name} value: {raw_value!r}; expected one of "
        "1, true, yes, on, 0, false, no, or off."
    )
    return None


def _resolve_device_action_enablement(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
) -> tuple[bool, bool]:
    """Resolve diagnostic gates with CLI > environment > default precedence."""
    actions_env = _parse_optional_env_bool(TD_DEVICE_ACTIONS_ENABLED_ENV_NAME, parser)
    reset_env = _parse_optional_env_bool(TD_DEVICE_RESET_ENABLED_ENV_NAME, parser)

    actions_enabled = False if args.disable_device_actions else (
        actions_env if actions_env is not None else True
    )
    reset_enabled = False if (
        not actions_enabled or args.disable_device_reset
    ) else (reset_env if reset_env is not None else True)
    return actions_enabled, reset_enabled


def _resolve_file_cache_max_age(
    args: argparse.Namespace,
    parser: argparse.ArgumentParser,
) -> tuple[int, str]:
    """Resolve cache max-age using CLI > ENV > default precedence."""
    if args.file_cache_max_age is not None:
        return args.file_cache_max_age, "cli"

    env_raw = os.environ.get(TD_FILE_CACHE_MAX_AGE_ENV_NAME)
    if env_raw is not None:
        try:
            parsed = int(env_raw)
        except ValueError:
            parser.error(
                f"Invalid {TD_FILE_CACHE_MAX_AGE_ENV_NAME} value: {env_raw!r}; "
                "expected a non-negative integer."
            )
        if parsed < 0:
            parser.error(
                f"Invalid {TD_FILE_CACHE_MAX_AGE_ENV_NAME} value: {env_raw!r}; "
                "expected a non-negative integer."
            )
        return parsed, "env"

    return TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT, "default"


def _resolve_action_cost_factor(parser: argparse.ArgumentParser) -> float:
    raw_value = os.environ.get(TD_ACTION_COST_FACTOR_ENV_NAME)
    if raw_value is None:
        return TD_ACTION_COST_FACTOR_DEFAULT
    try:
        factor = float(raw_value)
    except ValueError:
        parser.error(
            f"Invalid {TD_ACTION_COST_FACTOR_ENV_NAME} value: {raw_value!r}; "
            f"expected a finite number >= {TD_ACTION_COST_FACTOR_DEFAULT}."
        )
    max_cost = max(action.action_cost_s for action in FILE_ACTION_MAP.values())
    if (
        not math.isfinite(factor)
        or factor < TD_ACTION_COST_FACTOR_DEFAULT
        or not math.isfinite(factor * max_cost)
    ):
        parser.error(
            f"Invalid {TD_ACTION_COST_FACTOR_ENV_NAME} value: {raw_value!r}; "
            f"expected a finite number >= {TD_ACTION_COST_FACTOR_DEFAULT} "
            "that yields finite action timeouts."
        )
    return factor


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Start the Thread Network Topology Dashboard web server.",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="No-op: INFO logging is the default. Only --debug changes behaviour."
    )
    parser.add_argument(
        "--debug", "-d", action="store_true", help="Enable debug logging"
    )
    parser.add_argument(
        "--log-thread-secrets",
        action="store_true",
        help=(
            "Show Thread Network Key and PSKc in OTBR REST DEBUG response-body logs"
        ),
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("HOST", TD_WEB_HOST_ADDR),
        help=f"Host/address to bind to (default: '{TD_WEB_HOST_ADDR}', env: HOST)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PORT", TD_WEB_HOST_PORT)),
        help=f"Port to listen on (default: {TD_WEB_HOST_PORT}, env: PORT)",
    )
    parser.add_argument(
        "--file-cache-max-age",
        type=_non_negative_int,
        default=None,
        metavar="SECONDS",
        help=(
            f"Default max-age in seconds for data files "
            f"(CLI > {TD_FILE_CACHE_MAX_AGE_ENV_NAME} > "
            f"{TD_DATA_FILE_CACHE_MAX_AGE_DEFAULT})"
        ),
    )
    parser.add_argument("--datadir", default=None, help=TD_DATA_DIR_ARG_HELP)
    parser.add_argument(
        "--disable-device-actions",
        action="store_true",
        help=(
            "Disable active device diagnostics "
            f"(env: {TD_DEVICE_ACTIONS_ENABLED_ENV_NAME}; enabled by default)"
        ),
    )
    parser.add_argument(
        "--disable-device-reset",
        action="store_true",
        help=(
            "Disable destructive OTBR Reset Counters actions "
            f"(env: {TD_DEVICE_RESET_ENABLED_ENV_NAME}; enabled by default)"
        ),
    )
    return parser


@aiohttp.web.middleware
async def _hide_routine_logs(
    request: aiohttp.web.Request,
    handler: Callable[[aiohttp.web.Request], Awaitable[aiohttp.web.StreamResponse]],
) -> aiohttp.web.StreamResponse:
    if isinstance(request.match_info.route.resource, aiohttp.web.StaticResource):
        filename = request.match_info.get("filename")
        if filename and Path(filename).name in ROUTINE_LOG_NAMES:
            raise aiohttp.web.HTTPNotFound()
    return await handler(request)


def main(argv: Sequence[str] | None = None) -> int:
    global TD_ACTION_COST_FACTOR
    parser = build_parser()
    args = parser.parse_args(argv)
    configure_logging(args, parser)
    log_to_file = file_logging_enabled(parser)
    cache_max_age_s, cache_max_age_source = _resolve_file_cache_max_age(args, parser)
    device_actions_enabled, device_reset_enabled = _resolve_device_action_enablement(
        args, parser
    )
    TD_ACTION_COST_FACTOR = _resolve_action_cost_factor(parser)
    _set_default_file_cache_max_age(cache_max_age_s)

    td_data_dir_resolution = resolve_data_dir_with_source(
        data_dir=args.datadir)
    try:
        scheduler_settings = SchedulerSettings.from_env(
            _parse_optional_env_bool(TD_SCHEDULER_ENABLED_ENV_NAME, parser) is True,
            os.environ,
        )
    except ValueError as exc:
        parser.error(str(exc))

    with (
        routine_file_logging(td_data_dir_resolution.path, SERVER_LOG_NAME, queued=True)
        if log_to_file else nullcontext()
    ):
        return _run_server(
            args, td_data_dir_resolution, scheduler_settings, cache_max_age_source,
            cache_max_age_s, device_actions_enabled, device_reset_enabled,
        )


def _run_server(
    args: argparse.Namespace,
    td_data_dir_resolution: TDDataDirResolution,
    scheduler_settings: SchedulerSettings,
    cache_max_age_source: str,
    cache_max_age_s: int,
    device_actions_enabled: bool,
    device_reset_enabled: bool,
) -> int:
    static_root = Path(__file__).resolve().parent
    td_data_dir = td_data_dir_resolution.path
    logging.info(format_data_dir_log_message(td_data_dir_resolution))
    logging.info(
        "Data file cache max-age default: %s s (source: %s)",
        cache_max_age_s,
        cache_max_age_source,
    )
    logging.info("Data action timeout factor: %s", TD_ACTION_COST_FACTOR)

    app = aiohttp.web.Application(middlewares=[_hide_routine_logs])
    app[TD_DATA_DIR_APP_KEY] = td_data_dir
    app[TD_CATALOG_APP_KEY] = load_dataset_catalog()
    app[TD_SOURCE_CAPABILITIES_APP_KEY] = SourceCapabilityService()
    app[TD_DEVICE_ACTIONS_ENABLED_APP_KEY] = device_actions_enabled
    app[TD_DEVICE_RESET_ENABLED_APP_KEY] = device_reset_enabled
    app[TD_LOG_THREAD_SECRETS_APP_KEY] = args.log_thread_secrets
    app[TD_SCHEDULER_APP_KEY] = Scheduler(td_data_dir, scheduler_settings)

    async def _start_cleanup(app: aiohttp.web.Application) -> None:
        app[_CLEANUP_TASK_APP_KEY] = asyncio.create_task(
            _cleanup_job_registry_loop())

    async def _on_shutdown(app: aiohttp.web.Application) -> None:
        await app[TD_SCHEDULER_APP_KEY].stop_timer()
        # Cancel the periodic cleanup task.
        cleanup_task = app.get(_CLEANUP_TASK_APP_KEY)
        if cleanup_task is not None:
            cleanup_task.cancel()

        # Cancel short-cost synchronous tasks tracked by filename.
        short_tasks = list(_active_processes.values())
        for t in short_tasks:
            t.cancel()

        # Cancel all in-flight background job tasks and wait for them to finish.
        tasks = list(_background_tasks)
        for t in tasks:
            job_id = _job_id_by_task.get(t)
            job = _job_registry.get(job_id) if job_id else None
            if job and job.workflow_owner:
                _cancel_generic_job(job.job_id)
            else:
                t.cancel()

        action_tasks = list(_device_action_background_tasks)
        for t in action_tasks:
            t.cancel()

        wait_tasks = short_tasks + tasks + action_tasks
        if wait_tasks:
            await asyncio.gather(*wait_tasks, return_exceptions=True)

        _active_processes.clear()
        _job_runtime_registry.clear()
        _job_id_by_task.clear()
        _device_action_runtime_registry.clear()
        _device_action_job_id_by_task.clear()

    app.cleanup_ctx.append(_scheduler_lifetime)
    app.on_startup.append(_start_cleanup)
    app.on_shutdown.append(_on_shutdown)
    app.on_response_prepare.append(_set_static_cache_headers)

    # Specific routes are registered before the static catch-all.
    app.router.add_get("/", handle_root)
    app.router.add_get("/api/data/{filename}", handle_data_api)
    app.router.add_get("/api/capabilities", handle_capabilities_api)
    app.router.add_get("/api/catalog", handle_catalog_api)
    app.router.add_get("/api/jobs", handle_jobs_api)
    app.router.add_delete("/api/jobs", handle_jobs_cancel_api)
    app.router.add_get("/api/job/{job_id}", handle_job_api)
    app.router.add_delete("/api/job/{job_id}", handle_job_cancel_api)
    app.router.add_get("/api/scheduler", handle_scheduler_api)
    app.router.add_patch("/api/scheduler", handle_scheduler_api)
    app.router.add_post("/api/scheduler/run", handle_scheduler_run_api)
    app.router.add_get(
        "/api/device-actions", handle_device_actions_capabilities_api
    )
    app.router.add_post("/api/device-actions", handle_device_actions_api)
    app.router.add_get(
        "/api/device-action-jobs/{job_id}", handle_device_action_job_api
    )
    app.router.add_delete(
        "/api/device-action-jobs/{job_id}", handle_device_action_job_cancel_api
    )
    app.router.add_get("/api/device/{extAddress}", handle_device_get_api)
    app.router.add_patch("/api/device/{extAddress}", handle_device_patch_api)
    app.router.add_post("/api/device/{extAddress}/label-save", handle_device_label_save_api)
    app.router.add_get("/api/health/summary", handle_health_summary_api)
    app.router.add_get("/api/health/findings", handle_health_findings_api)
    app.router.add_get("/api/health/devices/{device_id}", handle_health_device_api)
    app.router.add_get("/api/health/observations", handle_health_observations_api)
    app.router.add_get(
        "/api/health/comparison-endpoints", handle_health_comparison_endpoints_api
    )
    app.router.add_get("/api/health/comparison", handle_health_comparison_pair_api)
    app.router.add_get("/api/health/comparisons", handle_health_comparisons_api)
    app.router.add_get("/api/health/comparisons/{comparison_id}", handle_health_comparison_api)
    app.router.add_get("/api/health/roster", handle_health_roster_api)
    app.router.add_get("/api/health/roster/{device_id}", handle_health_roster_device_api)
    app.router.add_patch(
        "/api/health/roster/{device_id}", handle_health_roster_device_patch_api
    )
    app.router.add_get("/api/health/latest", handle_health_latest_api)
    app.router.add_get("/api/health/capabilities", handle_health_capabilities_api)
    app.router.add_post("/api/health/process-dataset", handle_health_process_dataset_api)
    app.router.add_post("/api/health/purge", handle_health_purge_api)
    # Serve all static assets (HTML, JS, CSS, …) from the src/ directory.
    app.router.add_static(
        "/", static_root, show_index=False, follow_symlinks=False)

    logging.info("Starting tdash webserver dashboard (aiohttp)...")
    logging.info(
        "Binding to http://%s:%s (/ redirects to /tdash.html)",
        args.host or "localhost",
        args.port,
    )
    logging.info("Static files root: %s", static_root)
    logging.info("Data root: %s", td_data_dir)

    # Log data about the hobat database
    if os.path.exists(td_data_dir):
        db_files = [f for f in os.listdir(td_data_dir) if f.endswith(".db")]
        for db_file in db_files:
            db_path = os.path.join(td_data_dir, db_file)
            if os.path.isfile(db_path):
                # Show database file size in megabytes
                hobat_database_file_size_mb = os.path.getsize(db_path) / (1024 * 1024)  # size in megabytes
                logging.info("Hobat database file: %s (size: %.1f MB)", db_path, hobat_database_file_size_mb)

    try:
        aiohttp.web.run_app(
            app,
            host=args.host if args.host else None,
            port=args.port,
            access_log=logging.getLogger("aiohttp.access"),
        )
    except SchedulerLockError as exc:
        logging.error("%s", exc)
        return 1
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        alternative_port = args.port + 1 if args.port < 65535 else 65534
        logging.error(
            "Port %s is already in use on host %s. "
            "Stop the process using that port or rerun with a different --port "
            "(for example, --port %s). No alternate port was tried.",
            args.port,
            args.host or "all interfaces",
            alternative_port,
        )
        return 1
    return 0


if __name__ == "__main__":
    try:
        exit_code = main()
    except HealthManifestError as exc:
        _report_catalog_error(exc)
        exit_code = 1
    raise SystemExit(exit_code)
