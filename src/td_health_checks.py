"""Facts stored once per health check: source completeness and device state.

A check is one processed collection of the combined dataset.
"""

from __future__ import annotations

import json
import math
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from td_const import (
    HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME,
    HA_MATTER_WS_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
)
from td_health_roster import RosterFact

CHECK_DATASET_ID = "multi_source_unified"
CHECK_SCHEMA_VERSION = 12
NEEDS_UPGRADE = (
    "The health database must be upgraded first. Run 'td_cli health migrate --apply', "
    "or wait for the next health processing."
)
# Each source's own dataset, and the file whose digest identifies its collection.
CHECK_SOURCES = {
    "otbr-cli": ("otbr_cli_unified", OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME),
    "otbr-restapi": ("otbr_restapi_unified", OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME),
    "ha-matter-ws": ("ha_matter_ws_unified", HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME),
}
# In order of preference.
COUNTER_FILES = (
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    HA_MATTER_WS_DIAGNOSTICS_FETCH_ALL_FILENAME,
)
# Evidence older than this, next to the newest evidence, belongs to an earlier night.
SAME_NIGHT = timedelta(hours=12)
PARTITION_FIELD = "leaderData.partitionId"

CHANNEL_BUSY = "macChannelBusy"
FRAMES_GIVEN_UP = "macFramesGivenUp"
FRAMES_SENT = "macFramesSent"
RECEIVE_ERRORS = "macReceiveErrors"
FRAMES_HEARD = "macFramesHeard"
RAW_MAC_METRICS = (CHANNEL_BUSY, FRAMES_GIVEN_UP, FRAMES_SENT, RECEIVE_ERRORS, FRAMES_HEARD)
# Device details that only Home Assistant reports. No rule uses them.
RETRIES = "macRetries"
DAMAGED_FRAMES = "macDamagedFrames"
STORED_MAC_METRICS = (*RAW_MAC_METRICS, RETRIES, DAMAGED_FRAMES)

_OTBR_COUNTERS = {
    CHANNEL_BUSY: ("ifOutErrors",),
    FRAMES_GIVEN_UP: ("ifOutDiscards",),
    FRAMES_SENT: ("ifOutUcastPkts", "ifOutBroadcastPkts"),
    RECEIVE_ERRORS: ("ifInErrors",),
    FRAMES_HEARD: ("ifInUcastPkts", "ifInBroadcastPkts", "ifInErrors", "ifInDiscards"),
}
_HA_COUNTERS = {
    CHANNEL_BUSY: ("txErrCcaCount",),
    FRAMES_GIVEN_UP: ("txErrBusyChannelCount",),
    FRAMES_SENT: ("txTotalCount",),
    RECEIVE_ERRORS: (
        "rxErrNoFrameCount", "rxErrUnknownNeighborCount", "rxErrInvalidSrcAddrCount",
        "rxErrSecCount", "rxErrFcsCount", "rxErrOtherCount",
    ),
    FRAMES_HEARD: ("rxTotalCount",),
    RETRIES: ("txRetryCount",),
    DAMAGED_FRAMES: ("rxErrFcsCount",),
}


@dataclass(frozen=True)
class CheckFacts:
    sources: tuple[tuple[str, str], ...]
    devices: tuple[tuple[str, int | None, bool | None], ...]

    @property
    def otbr_complete(self) -> bool:
        return any(source.startswith("otbr-") for source in self.complete_sources)

    @property
    def complete_sources(self) -> tuple[str, ...]:
        return tuple(source for source, state in self.sources if state == "complete")


def raw_mac_counters(counters: Mapping[str, Any], filename: str) -> dict[str, float]:
    """Return the raw counters a device reported, leaving out any it did not fully report."""
    fields = _HA_COUNTERS if filename.startswith("td-ha-matter-ws-") else _OTBR_COUNTERS
    result = {}
    for metric, names in fields.items():
        values = [counters.get(name) for name in names]
        if all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0 for value in values
        ):
            result[metric] = float(sum(values))
    return result


def choose_partitions(
    claims: Iterable[tuple[str, str, Any, int | None, str | None]],
) -> dict[str, int]:
    """Pick one partition per device from (device, file, value, rank, source time) claims."""
    values: dict[tuple[str, str], set[int]] = {}
    ranks: dict[str, int] = {}
    times: dict[str, datetime] = {}
    for device_id, filename, value, rank, source_time in claims:
        # A list holds the conflicting values one source reported for one device.
        values.setdefault((device_id, filename), set()).update(
            value if isinstance(value, list) else [value]
        )
        ranks[filename] = rank or 0
        if source_time:
            times[filename] = datetime.fromisoformat(source_time)
    newest = max(times.values(), default=None)
    chosen: dict[str, tuple[tuple[int, str], int]] = {}
    for (device_id, filename), options in values.items():
        if len(options) != 1:
            continue
        if filename in times and newest - times[filename] > SAME_NIGHT:
            continue
        order = (-ranks[filename], filename)
        if device_id not in chosen or order < chosen[device_id][0]:
            chosen[device_id] = (order, next(iter(options)))
    return {device_id: value for device_id, (_, value) in sorted(chosen.items())}


def build_check_facts(
    *, source_states: Mapping[str, str], observed_device_ids: Iterable[str],
    roster_facts: Iterable[RosterFact], source_times: Mapping[str, str | None],
    ha_available: Mapping[str, bool],
) -> CheckFacts:
    partitions = choose_partitions(
        (fact.device_id, fact.source_file, json.loads(fact.value_json), fact.source_rank,
         source_times.get(fact.source_file))
        for fact in roster_facts if fact.field_key == PARTITION_FIELD
    )
    return CheckFacts(
        tuple((source, source_states.get(source, "unknown")) for source in CHECK_SOURCES),
        tuple(
            (device_id, partitions.get(device_id), ha_available.get(device_id))
            for device_id in sorted(observed_device_ids)
            if device_id in partitions or device_id in ha_available
        ),
    )


def insert_check_facts(
    connection: sqlite3.Connection, observation_id: str, facts: CheckFacts,
) -> None:
    connection.executemany(
        "INSERT INTO check_sources(observation_id, source, state) VALUES (?, ?, ?)",
        ((observation_id, *row) for row in facts.sources),
    )
    connection.executemany(
        """INSERT INTO check_devices(observation_id, device_id, partition_id, ha_available)
           VALUES (?, ?, ?, ?)""",
        ((observation_id, *row) for row in facts.devices),
    )


def migrate(connection: sqlite3.Connection) -> None:
    """Add the check tables and fill in what the stored nights still show."""
    connection.execute("""CREATE TABLE check_sources (
        observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        state TEXT NOT NULL
            CHECK (state IN ('complete','degraded','partial','missing','unknown')),
        backfilled INTEGER NOT NULL DEFAULT 0 CHECK (backfilled IN (0, 1)),
        PRIMARY KEY (observation_id, source))""")
    connection.execute("""CREATE TABLE check_devices (
        observation_id TEXT NOT NULL REFERENCES observations(observation_id) ON DELETE CASCADE,
        device_id TEXT NOT NULL REFERENCES devices(device_id) ON DELETE CASCADE,
        partition_id INTEGER,
        ha_available INTEGER CHECK (ha_available IN (0, 1)),
        PRIMARY KEY (observation_id, device_id))""")
    for source, (dataset_id, filename) in CHECK_SOURCES.items():
        connection.execute(
            """INSERT INTO check_sources(observation_id, source, state, backfilled)
               SELECT o.observation_id, ?, CASE
                   WHEN s.state='provisional' THEN 'partial'
                   WHEN s.state='valid' AND s.digest<>'' THEN COALESCE((
                       SELECT single.completeness FROM observations single
                       JOIN observation_sources original USING (observation_id)
                       WHERE single.dataset_id=? AND single.network_id=o.network_id
                       AND original.filename=s.filename AND original.digest=s.digest
                       ORDER BY CASE single.completeness
                           WHEN 'complete' THEN 0 WHEN 'degraded' THEN 1 ELSE 2 END LIMIT 1
                   ), 'unknown')
                   ELSE 'missing' END, 1
               FROM observations o LEFT JOIN observation_sources s
                   ON s.observation_id=o.observation_id AND s.filename=?
               WHERE o.dataset_id=?""",
            (source, dataset_id, filename, CHECK_DATASET_ID),
        )
    claims: dict[str, list] = {}
    for row in connection.execute(
        """SELECT f.observation_id, f.device_id, f.source_file, f.value_json, f.source_rank,
                  f.source_observed_at
           FROM device_fact_samples f JOIN observations o USING (observation_id)
           WHERE o.dataset_id=? AND f.field_key=?""",
        (CHECK_DATASET_ID, PARTITION_FIELD),
    ):
        claims.setdefault(row[0], []).append(
            (row[1], row[2], json.loads(row[3]), row[4], row[5])
        )
    connection.executemany(
        "INSERT INTO check_devices(observation_id, device_id, partition_id) VALUES (?, ?, ?)",
        (
            (observation_id, device_id, partition)
            for observation_id, rows in claims.items()
            for device_id, partition in choose_partitions(rows).items()
        ),
    )
