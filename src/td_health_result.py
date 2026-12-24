"""Work out network health from stored facts. Never writes, collects or saves a result."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from statistics import median
from typing import Any

from td_const import HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME
from td_health_checks import (
    CHANNEL_BUSY, CHECK_DATASET_ID, CHECK_SOURCES, COUNTER_FILES, DAMAGED_FRAMES, FRAMES_GIVEN_UP,
    FRAMES_HEARD, FRAMES_SENT, RAW_MAC_METRICS, RECEIVE_ERRORS, RETRIES, SAME_NIGHT,
    STORED_MAC_METRICS,
)
from td_health_graph import GraphEdge, analyze_undirected_graph

RESULT_VERSION = 1

# When a check counts.
MIN_COMPARE_GAP = timedelta(hours=12)
MAX_CHECK_AGE = timedelta(hours=36)
# Rules 1 to 9.
MANY_OFFLINE_SHARE = 0.15
UNSTABLE_PARENT_CHANGES = 2
NETWORK_EVENT_SHARE = 0.25
NETWORK_EVENT_DEVICES = 3
MAIN_PARTITION_SHARE = 0.75
WEAK_LINK_LOSS = 0.05
# Rules 10 to 12. "Busy" is busy attempts per 100 frames sent.
MIN_FRAMES_SENT = 100
BUSY_LIMIT = 10
BUSY_RISE_MINIMUM = 3
GIVEN_UP_SHARE = 0.01
GIVEN_UP_FRAMES = 10
MIN_RECEIVE_ERRORS = 1000
USUAL_MULTIPLE = 2
USUAL_NIGHTS = 7
USUAL_MINIMUM_NIGHTS = 3
# Likely cause of a weak link.
FAR_RSSI = -90
STRONG_RSSI = -80

OTBR_SOURCES = ("otbr-cli", "otbr-restapi")
SOURCE_NAMES = {
    "otbr-cli": "OTBR CLI", "otbr-restapi": "OTBR REST", "ha-matter-ws": "Home Assistant",
}
_HA_FILE = HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME
_ROUTER_ROLES = frozenset({"router", "leader", "border router"})
_CHILD_ROLES = frozenset({"child", "reed", "fed", "med", "sed", "ssed", "enddevice", "end device"})
_PARENT_METRICS = ("parentChanges", "partitionIdChanges")
_PROBLEM, _ATTENTION = "problem", "attention"
_RATINGS = {
    "good": "Good", "needs-attention": "Needs attention",
    "problem": "Problem", "not-checked": "Not checked",
}


class HealthResultError(ValueError):
    """The requested check does not exist."""


def _is_otbr(filename: str) -> bool:
    return filename.startswith("td-otbr-")


def _is_ha(filename: str) -> bool:
    return filename.startswith("td-ha-matter-ws-")


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count} {singular if count == 1 else plural or singular + 's'}"


@dataclass(frozen=True)
class _Check:
    check_id: str
    network_name: str | None
    observed_at: str
    at: datetime
    digests: Mapping[str, str]
    evidence: frozenset[str]
    states: Mapping[str, str]
    backfilled: bool
    fresh: frozenset[str]
    times: Mapping[str, datetime]

    @property
    def complete_sources(self) -> list[str]:
        return [
            source for source in OTBR_SOURCES
            if self.states.get(source) == "complete" and CHECK_SOURCES[source][1] in self.fresh
        ]

    @property
    def complete(self) -> bool:
        return bool(self.complete_sources)

    @property
    def knows_ha(self) -> bool:
        return not self.backfilled and _HA_FILE in self.fresh

    def document(self) -> dict[str, Any]:
        return {
            "checkId": self.check_id, "collectedAt": self.at.isoformat(),
            "observedAt": self.observed_at, "sources": dict(self.states),
        }


@dataclass
class _Device:
    role: str | None = None
    state: str | None = None
    border_router: bool = False
    partition: int | None = None
    available: bool | None = None
    in_ha: bool = False
    in_otbr: bool = False
    addresses: set[str] = field(default_factory=set)

    @property
    def present(self) -> bool:
        return self.in_otbr or self.available is True


@dataclass(frozen=True)
class _Link:
    kind: str
    reporter: str
    peer: str
    loss: float | None
    rssi: float | None


@dataclass(frozen=True)
class _Radio:
    source: str
    restarted: bool
    sent: float
    busy: float | None
    given_up: float | None
    errors: float | None
    error_share: float | None

    def document(self) -> dict[str, Any]:
        return {
            "source": self.source, "restarted": self.restarted, "framesSent": int(self.sent),
            "channelBusyPer100": _rounded(self.busy),
            "framesGivenUp": None if self.given_up is None else int(self.given_up),
            "receiveErrors": None if self.errors is None else int(self.errors),
            "receiveErrorShare": _rounded(self.error_share, 4),
        }


def _rounded(value: float | None, digits: int = 1) -> float | None:
    return None if value is None else round(value, digits)


@dataclass
class _Evaluation:
    items: list[dict[str, Any]]
    weak_links: list[dict[str, Any]]
    weak_pairs: frozenset[tuple[str, str]]
    not_seen: list[str]
    compared: int
    observed: int

    @cached_property
    def keys(self) -> frozenset[str]:
        return frozenset(item["key"] for item in (*self.items, *self.weak_links))


class HealthHistory:
    """Stored checks of one network, newest first. Loads each check's facts once."""

    def __init__(
        self, connection: sqlite3.Connection, network_id: str, *,
        names: Mapping[str, str] | None = None, previous: Mapping[str, str] | None = None,
    ):
        self._connection = connection
        self.network_id = network_id
        self._names = names or {}
        self._previous = previous or {}
        self._cache: dict[tuple, Any] = {}
        self._stored: list[_Check] = []
        self._replaced_by: dict[str, str] = {}
        self.checks = self._load_checks()
        self.expected: dict[str, datetime | None] = {}
        self._roster_labels: dict[str, str] = {}
        roster = connection.execute(
            """SELECT device_id, roster_state, expected_since, label FROM expected_devices
               WHERE network_id=? ORDER BY device_id""", (network_id,),
        ).fetchall()
        listed = {row[0] for row in roster}
        for device_id, state, since, label in roster:
            current = self.current(device_id)
            # The entry for the current address replaces one left under an earlier address.
            if current != device_id and current in listed:
                continue
            if label:
                self._roster_labels[current] = label
            if state == "expected":
                self.expected[current] = _instant(since) if since else None

    # Identity

    def current(self, device_id: str) -> str:
        return self._previous.get(device_id, device_id)

    def name(self, device_id: str) -> str:
        return (
            self._names.get(device_id) or self._roster_labels.get(device_id)
            or f"…{device_id[-8:]}"
        )

    def device(self, device_id: str) -> dict[str, str]:
        return {"deviceId": device_id, "name": self.name(device_id)}

    def named(self, device_ids: Iterable[str]) -> list[dict[str, str]]:
        return sorted(
            map(self.device, set(device_ids)),
            key=lambda item: (item["name"].casefold(), item["deviceId"]),
        )

    # Checks

    def _load_checks(self) -> list[_Check]:
        states: dict[str, dict[str, str]] = {}
        backfilled = set()
        for check_id, source, state, filled in self._connection.execute(
            """SELECT c.observation_id, c.source, c.state, c.backfilled
               FROM check_sources c JOIN observations o USING (observation_id)
               WHERE o.network_id=? AND o.dataset_id=?""", (self.network_id, CHECK_DATASET_ID),
        ):
            states.setdefault(check_id, {})[source] = state
            if filled:
                backfilled.add(check_id)
        files: dict[str, list[tuple[str, str, datetime | None]]] = {}
        for check_id, filename, digest, observed in self._connection.execute(
            """SELECT s.observation_id, s.filename, s.digest, s.source_observed_at
               FROM observation_sources s JOIN observations o USING (observation_id)
               WHERE o.network_id=? AND o.dataset_id=? AND s.digest<>''
               AND s.state IN ('valid', 'provisional')""", (self.network_id, CHECK_DATASET_ID),
        ):
            files.setdefault(check_id, []).append(
                (filename, digest, _instant(observed) if observed else None)
            )
        loaded = []
        diagnostics = {CHECK_SOURCES[source][1]: source for source in OTBR_SOURCES}
        for check_id, name, observed_at, ingested_at in self._connection.execute(
            """SELECT observation_id, network_name, observed_at, ingested_at FROM observations
               WHERE network_id=? AND dataset_id=?""", (self.network_id, CHECK_DATASET_ID),
        ):
            sources = files.get(check_id, [])
            times = {filename: time for filename, _, time in sources if time}
            at = max((times[name] for name in diagnostics if name in times),
                     default=_instant(observed_at))
            fresh = frozenset(
                filename for filename, _, time in sources if time is None or at - time <= SAME_NIGHT
            )
            digests = {
                diagnostics[filename]: digest for filename, digest, _ in sources
                if filename in diagnostics and filename in fresh
            }
            source_states = states.get(check_id, {})
            complete = {
                digest for source, digest in digests.items()
                if source_states.get(source) == "complete"
            }
            loaded.append((at, _instant(ingested_at), _Check(
                check_id, name, observed_at, at, digests,
                frozenset(complete or digests.values()), source_states, check_id in backfilled,
                fresh, times,
            )))
        loaded.sort(key=lambda row: (row[0], row[1], row[2].check_id))
        self._stored = [check for *_, check in reversed(loaded)]
        # Processing again with only newer Home Assistant files adds no new OTBR evidence.
        checks: list[_Check] = []
        seen: set[str] = set()
        for *_, check in loaded:
            if checks and check.evidence and check.evidence <= seen:
                self._replaced_by[checks[-1].check_id] = check.check_id
                checks[-1] = check
                seen.update(check.digests.values())
            else:
                checks.append(check)
                seen = set(check.digests.values())
        return checks[::-1]

    def find(self, check_id: str | None) -> _Check:
        while check_id in self._replaced_by:
            check_id = self._replaced_by[check_id]
        for check in self.checks:
            if check_id is None or check.check_id == check_id:
                return check
        raise HealthResultError(f"No stored check {check_id}")

    def before(self, check: _Check) -> _Check | None:
        """Return the newest check at least one night older."""
        return next(
            (item for item in self.checks if check.at - item.at >= MIN_COMPARE_GAP), None,
        )

    def collections(self, source: str) -> list[frozenset[str]]:
        """Return the addresses one OTBR source saw in each of its complete collections, newest first."""
        prefix = f"td-{source}-"
        found: dict[str, set[str]] = {}
        for check in self._stored:
            if source not in check.complete_sources:
                continue
            seen = found.setdefault(check.digests[source], set())
            for address, files in self._connection.execute(
                "SELECT device_id, source_files_json FROM device_samples WHERE observation_id=?",
                (check.check_id,),
            ):
                if any(name.startswith(prefix) and name in check.fresh for name in json.loads(files)):
                    seen.add(address)
        return list(map(frozenset, found.values()))

    def _once(self, name: str, check: _Check, load: Callable[[_Check], Any]) -> Any:
        key = name, check.check_id
        if key not in self._cache:
            self._cache[key] = load(check)
        return self._cache[key]

    # Facts

    def devices(self, check: _Check) -> dict[str, _Device]:
        return self._once("devices", check, self._load_devices)

    def _load_devices(self, check: _Check) -> dict[str, _Device]:
        devices: dict[str, _Device] = {}
        rows = self._connection.execute(
            """SELECT d.device_id, d.role, d.state, d.is_border_router, d.source_files_json,
                      c.partition_id, c.ha_available
               FROM device_samples d LEFT JOIN check_devices c USING (observation_id, device_id)
               WHERE d.observation_id=?""", (check.check_id,),
        ).fetchall()
        # The current address decides when a device is also listed under an earlier one.
        rows.sort(key=lambda row: (row[0] in self._previous, row[0]))
        for address, role, state, border_router, files, partition, available in rows:
            device = devices.setdefault(self.current(address), _Device())
            files = [name for name in json.loads(files) if name in check.fresh]
            in_otbr = any(map(_is_otbr, files))
            if _HA_FILE in files:
                device.in_ha = True
                if available is not None:
                    device.available = bool(available) or device.available is True
            if in_otbr or (available and _HA_FILE in files):
                device.addresses.add(address)
            device.in_otbr |= in_otbr
            device.border_router |= in_otbr and bool(border_router)
            device.role = device.role or role
            device.state = device.state or state
            if device.partition is None:
                device.partition = partition
        return devices

    def present(self, check: _Check) -> set[str]:
        return {key for key, device in self.devices(check).items() if device.present}

    def present_addresses(self, check: _Check) -> set[str]:
        return {address for device in self.devices(check).values() if device.present
                for address in device.addresses}

    def links(self, check: _Check) -> list[_Link]:
        return self._once("links", check, self._load_links)

    def _load_links(self, check: _Check) -> list[_Link]:
        links = []
        for kind, reporter, peer, loss, average, last, files in self._connection.execute(
            """SELECT s.relationship_type, r.from_device_id, r.to_device_id, s.message_error_rate,
                      s.average_rssi, s.last_rssi, s.source_files_json
               FROM relationship_samples s JOIN relationships r USING (relationship_id)
               WHERE s.observation_id=? ORDER BY relationship_id""", (check.check_id,),
        ):
            files = json.loads(files)
            reporter, peer = self.current(reporter), self.current(peer)
            if reporter == peer or not check.fresh.intersection(files):
                continue
            # Home Assistant rates stored before this table existed are 100 times too high.
            if check.backfilled and any(map(_is_ha, files)):
                loss = None
            links.append(_Link(kind, reporter, peer, loss, last if average is None else average))
        return links

    def counters(self, check: _Check) -> dict[tuple[str, str], tuple[str, dict[str, float]]]:
        return self._once("counters", check, self._load_counters)

    def _load_counters(self, check: _Check) -> dict[tuple[str, str], tuple[str, dict[str, float]]]:
        files = [name for name in COUNTER_FILES if name in check.fresh]
        metrics = (*_PARENT_METRICS, *STORED_MAC_METRICS)
        by_address: dict[tuple[str, str], dict[str, float]] = {}
        for address, filename, metric, value in self._connection.execute(
            f"""SELECT device_id, source_file, metric, value FROM metric_samples
                WHERE observation_id=? AND metric IN ({','.join('?' * len(metrics))})
                AND source_file IN ({','.join('?' * len(files))})""",
            (check.check_id, *metrics, *files),
        ):
            by_address.setdefault((address, filename), {})[metric] = value
        result: dict[tuple[str, str], tuple[str, dict[str, float]]] = {}
        for (address, filename), values in sorted(
            by_address.items(), key=lambda item: (item[0][0] in self._previous, item[0]),
        ):
            result.setdefault((self.current(address), filename), (address, values))
        return result

    # Comparisons with the night before

    def _increases(
        self, check: _Check, needed: tuple[str, ...], group: tuple[str, ...],
        files: tuple[str, ...] = COUNTER_FILES,
    ) -> dict[str, tuple[str, bool, dict[str, float]]]:
        """Return each device's counter increases since the night before, from one source."""
        before = self.before(check)
        if before is None:
            return {}
        old, new = self.counters(before), self.counters(check)
        result = {}
        for device_id in sorted({key[0] for key in new}):
            for filename in files:
                first, last = old.get((device_id, filename)), new.get((device_id, filename))
                # A new address starts new counters.
                if first is None or last is None or first[0] != last[0]:
                    continue
                start, end = first[1], last[1]
                if any(metric not in start or metric not in end for metric in needed):
                    continue
                # Home Assistant can repeat old counters. Nights stored earlier cannot show it.
                if (_is_ha(filename) and FRAMES_SENT in start and FRAMES_SENT in end
                        and end[FRAMES_SENT] in (0, start[FRAMES_SENT])):
                    continue
                shared = [metric for metric in group if metric in start and metric in end]
                restarted = any(end[metric] < start[metric] for metric in shared)
                result[device_id] = filename, restarted, {
                    metric: end[metric] - (0 if restarted else start[metric]) for metric in shared
                }
                break
        return result

    def moves(self, check: _Check) -> dict[str, dict[str, float]]:
        """Return parent and partition changes since the night before."""
        return self._once("moves", check, lambda item: {
            device_id: values
            for device_id, (_, _, values) in self._increases(
                item, _PARENT_METRICS, _PARENT_METRICS,
            ).items()
        })

    def radio(self, check: _Check) -> dict[str, _Radio]:
        return self._once("radio", check, self._load_radio)

    def _load_radio(self, check: _Check) -> dict[str, _Radio]:
        end = self.counters(check)
        result = {}
        for device_id, (filename, restarted, values) in self._increases(
            check, (FRAMES_SENT,), RAW_MAC_METRICS,
        ).items():
            if values[FRAMES_SENT] < MIN_FRAMES_SENT:
                continue
            if _is_ha(filename):
                # Matter reports zero for a counter the device does not support.
                totals = end[device_id, filename][1]
                values = {metric: value for metric, value in values.items() if totals[metric]}
            result[device_id] = _radio(filename, restarted, values)
        return result

    def usual(self, check: _Check) -> dict[str, dict[str, float]]:
        """Return the middle value of each device's earlier nights."""
        return self._once("usual", check, self._load_usual)

    def _load_usual(self, check: _Check) -> dict[str, dict[str, float]]:
        nights: dict[str, dict[str, list[float]]] = {}
        for _ in range(USUAL_NIGHTS):
            check = self.before(check)
            if check is None:
                break
            for device_id, radio in self.radio(check).items():
                for name, value in (("busy", radio.busy), ("errorShare", radio.error_share)):
                    if value is not None:
                        nights.setdefault(device_id, {}).setdefault(name, []).append(value)
        return {
            device_id: {
                name: median(values) for name, values in signals.items()
                if len(values) >= USUAL_MINIMUM_NIGHTS
            }
            for device_id, signals in nights.items()
        }

    def collection_radio(self, check: _Check) -> dict[str, _Radio]:
        """Return the level between the OTBR readings, which includes Hobat's own traffic."""
        files = sorted(
            (CHECK_SOURCES[source][1] for source in OTBR_SOURCES
             if CHECK_SOURCES[source][1] in check.fresh & check.times.keys()),
            key=check.times.__getitem__,
        )
        if len(files) != 2:
            return {}
        counters, result = self.counters(check), {}
        for device_id in {key[0] for key in counters}:
            first, last = (counters.get((device_id, name)) for name in files)
            if first is None or last is None or first[0] != last[0]:
                continue
            shared = [metric for metric in RAW_MAC_METRICS if metric in first[1] and metric in last[1]]
            values = {metric: last[1][metric] - first[1][metric] for metric in shared}
            if values.get(FRAMES_SENT, 0) > 0 and min(values.values()) >= 0:
                result[device_id] = _radio(files[1], False, values)
        return result

    def ha_extras(self, check: _Check) -> dict[str, dict[str, float]]:
        """Return retries and damaged frames since the night before, which only Matter reports."""
        end = self.counters(check)
        return {
            device_id: {
                metric: value for metric, value in values.items()
                if metric != FRAMES_SENT and end[device_id, filename][1][metric]
            }
            for device_id, (filename, _, values) in self._increases(
                check, (FRAMES_SENT,), (FRAMES_SENT, RETRIES, DAMAGED_FRAMES),
                tuple(filter(_is_ha, COUNTER_FILES)),
            ).items()
        }

    # Links

    def losses(self, check: _Check) -> dict[tuple[str, str], tuple[float, str, str]]:
        """Return each pair's higher loss, with the sender that reported it and the receiver."""
        return self._once("losses", check, self._load_losses)

    def _load_losses(self, check: _Check) -> dict[tuple[str, str], tuple[float, str, str]]:
        losses: dict[tuple[str, str], tuple[float, str, str]] = {}
        for link in self.links(check):
            if link.loss is not None:
                pair = _pair(link.reporter, link.peer)
                losses[pair] = max(
                    losses.get(pair, (-1.0, "", "")), (link.loss, link.reporter, link.peer),
                )
        return losses

    def weak_pairs(self, check: _Check) -> frozenset[tuple[str, str]]:
        before = self.before(check)
        if before is None:
            return frozenset()
        return frozenset.intersection(*(
            frozenset(pair for pair, (loss, *_) in self.losses(item).items() if loss >= WEAK_LINK_LOSS)
            for item in (check, before)
        ))

    def _signal(self, check: _Check, sender: str, receiver: str) -> float | None:
        """Return the sender's signal as heard by the receiver, or else the other direction."""
        signals: dict[tuple[str, str], float] = {
            (link.reporter, link.peer): link.rssi
            for link in self.links(check) if link.rssi is not None
        }
        return signals.get((receiver, sender), signals.get((sender, receiver)))

    def measurements(self, check: _Check, device_id: str) -> dict[str, Any]:
        """Return one device's links and other readings exactly as they were stored."""
        addresses = [device_id, *sorted(
            old for old, current in self._previous.items() if current == device_id
        )]
        marks = ",".join("?" * len(addresses))
        links = []
        for row in self._connection.execute(
            f"""SELECT s.relationship_type, r.from_device_id, r.to_device_id, s.average_rssi,
                       s.last_rssi, s.link_margin, s.link_quality_in, s.link_quality_out,
                       s.message_error_rate, s.frame_error_rate, s.queued_message_count,
                       s.source_files_json
                FROM relationship_samples s JOIN relationships r USING (relationship_id)
                WHERE s.observation_id=? AND (r.from_device_id IN ({marks}) OR r.to_device_id IN ({marks}))
                ORDER BY relationship_id""", (check.check_id, *addresses, *addresses),
        ):
            kind, reporter, peer, average, last, margin, lq_in, lq_out, loss, errors, queued, files = row
            files = json.loads(files)
            reporter, peer = self.current(reporter), self.current(peer)
            if reporter == peer or not check.fresh.intersection(files):
                continue
            # Home Assistant rates stored before this table existed are 100 times too high.
            if check.backfilled and any(map(_is_ha, files)):
                loss = errors = None
            links.append({
                "kind": kind, "reporter": self.device(reporter), "peer": self.device(peer),
                "signalDbm": last if average is None else average, "linkMarginDb": margin,
                "linkQualityIn": lq_in, "linkQualityOut": lq_out, "messageLoss": _rounded(loss, 4),
                "frameErrors": _rounded(errors, 4), "queuedMessages": queued, "sourceFiles": files,
            })
        readings: dict[str, float] = {}
        timeouts = []
        for metric, value, filename in self._connection.execute(
            f"""SELECT metric, value, source_file FROM metric_samples
                WHERE observation_id=? AND device_id IN ({marks})
                AND metric IN ('routerRolePercent', 'diagnosticTimeout') ORDER BY source_file""",
            (check.check_id, *addresses),
        ):
            if filename not in check.fresh:
                continue
            if metric == "diagnosticTimeout":
                timeouts.append(filename)
            else:
                readings.setdefault(metric, value)
        return {
            "links": links, "routerRolePercent": readings.get("routerRolePercent"),
            "diagnosticTimeouts": timeouts,
        }

    # Presence

    def absences(self, check: _Check) -> tuple[list[str], list[str]]:
        """Return devices absent from two complete checks in a row, and only from the newest."""
        position = next(
            index for index, item in enumerate(self.checks) if item.check_id == check.check_id
        )
        waiting = dict(self.expected)
        missed: Counter[str] = Counter()
        complete = 0
        for item in self.checks[position:]:
            present = self.present(item)
            waiting = {key: since for key, since in waiting.items() if key not in present}
            if item.complete:
                complete += 1
                missed.update(
                    key for key, since in waiting.items()
                    if missed[key] == complete - 1 and (since is None or since <= item.at)
                )
                if complete == 2:
                    break
        return (
            sorted(key for key, count in missed.items() if count == 2),
            sorted(key for key, count in missed.items() if count == 1),
        )

    def last_seen(self, check: _Check, device_id: str) -> datetime | None:
        return next(
            (item.at for item in self.checks
             if item.at <= check.at and device_id in self.present(item)), None,
        )

    # Rules

    def evaluate(self, check: _Check) -> _Evaluation:
        return self._once("evaluation", check, self._evaluate)

    def _item(
        self, rule: str, title: str, device_ids: Iterable[str], summary: str, *,
        severity: str = _ATTENTION, network: bool = False, **evidence: Any,
    ) -> dict[str, Any]:
        device_ids = sorted(device_ids)
        return {
            "key": rule if network else ":".join((rule, *device_ids)), "rule": rule,
            "severity": severity, "title": title, "summary": summary,
            "devices": self.named(device_ids), "evidence": evidence,
        }

    def _evaluate(self, check: _Check) -> _Evaluation:
        devices = self.devices(check)
        moves = self.moves(check)
        offline, not_seen = self.absences(check)
        radio_items, busy_devices = self._radio_items(check)
        items = [
            *self._offline_items(check, offline),
            *self._partition_items(check, moves),
            *self._attachment_items(devices, moves),
            *self._structure_items(check),
            *radio_items,
        ]
        items.sort(key=lambda item: item["severity"] != _PROBLEM)
        weak = self.weak_pairs(check)
        return _Evaluation(
            items, self._weak_link_items(check, weak, busy_devices), weak, not_seen,
            len(moves), len(self.present(check)),
        )

    def _offline_items(self, check: _Check, offline: list[str]) -> list[dict[str, Any]]:
        items = []
        expected = sum(since is None or since <= check.at for since in self.expected.values())
        many = len(offline) > MANY_OFFLINE_SHARE * expected
        devices = self.devices(check)
        for device_id in offline:
            seen = self.last_seen(check, device_id)
            device = devices.get(device_id)
            unavailable = device is not None and device.available is False
            summary = "Not seen in the last two complete checks."
            if unavailable:
                summary += " Home Assistant reports it unavailable too."
            items.append(self._item(
                "offline", "Offline", [device_id], summary,
                severity=_PROBLEM if many else _ATTENTION, expectedDevices=expected,
                lastSeenAt=seen.isoformat() if seen else None,
                homeAssistant="unavailable" if unavailable else "unknown",
            ))
        return items

    def _partition_items(
        self, check: _Check, moves: Mapping[str, Mapping[str, float]],
    ) -> list[dict[str, Any]]:
        items = []
        moved = [key for key, values in moves.items() if values["partitionIdChanges"] >= 1]
        if len(moved) >= NETWORK_EVENT_DEVICES and len(moved) >= NETWORK_EVENT_SHARE * len(moves):
            items.append(self._item(
                "network-event", "The network was disrupted", moved,
                f"{len(moved)} of {len(moves)} compared devices changed partition since last night.",
                severity=_PROBLEM, network=True, changed=len(moved), compared=len(moves),
            ))
        partitions: dict[int, list[str]] = {}
        for device_id, device in self.devices(check).items():
            if device.partition is not None and device.present:
                partitions.setdefault(device.partition, []).append(device_id)
        if len(partitions) > 1:
            total = sum(map(len, partitions.values()))
            largest = max(partitions, key=lambda key: (len(partitions[key]), -key))
            share = len(partitions[largest]) / total
            items.append(self._item(
                "split", "The network is split",
                (device_id for key, members in partitions.items() if key != largest
                 for device_id in members),
                f"Devices report {len(partitions)} partitions. The largest holds "
                f"{len(partitions[largest])} of {total} devices.",
                severity=_PROBLEM if share < MAIN_PARTITION_SHARE else _ATTENTION, network=True,
                partitions={str(key): len(members) for key, members in sorted(partitions.items())},
            ))
        return items

    def _attachment_items(
        self, devices: Mapping[str, _Device], moves: Mapping[str, Mapping[str, float]],
    ) -> list[dict[str, Any]]:
        items = [
            self._item(
                "not-attached", "Not attached", [device_id],
                f"The device reports that it is {device.state.lower()}.", state=device.state.lower(),
            )
            for device_id, device in sorted(devices.items())
            if (device.state or "").lower() in {"detached", "disabled", "orphaned"} and device.present
        ]
        for device_id, values in sorted(moves.items()):
            count = int(values["parentChanges"])
            if count >= UNSTABLE_PARENT_CHANGES:
                items.append(self._item(
                    "parent-changes", "Keeps changing parent", [device_id],
                    f"Changed parent {count} times since last night.", parentChanges=count,
                ))
        return items

    def _structure_items(self, check: _Check) -> list[dict[str, Any]]:
        # Missing evidence cannot prove that something is the only one.
        if not check.complete:
            return []
        devices = {key: device for key, device in self.devices(check).items() if device.present}
        border_routers = [key for key, device in devices.items() if device.border_router]
        routers = [
            key for key, device in devices.items() if (device.role or "").lower() in _ROUTER_ROLES
        ]
        items = []
        if len(border_routers) == 1:
            items.append(self._item(
                "one-border-router", "Only one border router", border_routers,
                "If it fails, Thread devices lose their connection to your home network.",
                network=True,
            ))
        if len(routers) == 1:
            items.append(self._item(
                "one-router", "Only one router", routers,
                "Every other device depends on it.", network=True,
            ))
        graph = analyze_undirected_graph(routers, (
            GraphEdge(f"{link.reporter}|{link.peer}", link.reporter, link.peer)
            for link in self.links(check) if link.kind == "router-neighbor"
        ))
        critical = set(graph.articulation_device_ids)
        for device_id in sorted(critical):
            items.append(self._item(
                "critical-router", "Single point of failure", [device_id],
                "The network would split if this router failed.",
            ))
        for pair in sorted({_pair(*key.split("|")) for key in graph.bridge_relationship_ids}):
            if not critical.intersection(pair):
                items.append(self._item(
                    "critical-link", "Single point of failure", pair,
                    "The network would split if the link between these routers failed.",
                ))
        return items

    def _radio_items(self, check: _Check) -> tuple[list[dict[str, Any]], set[str]]:
        radio, usual = self.radio(check), self.usual(check)
        busy_items, error_items, other = [], [], []
        for device_id, signal in sorted(radio.items()):
            normal = usual.get(device_id, {})
            busy, usual_busy = signal.busy, normal.get("busy")
            if busy is not None and (busy >= BUSY_LIMIT or (
                usual_busy is not None and busy >= BUSY_RISE_MINIMUM
                and busy >= USUAL_MULTIPLE * usual_busy
            )):
                busy_items.append(self._item(
                    "channel-busy", "Busy or noisy channel", [device_id],
                    f"The channel was busy {busy:.1f} times per 100 frames sent"
                    + (f"; usually {usual_busy:.1f}." if usual_busy is not None else "."),
                    usualPer100=_rounded(usual_busy), **signal.document(),
                ))
            if (
                signal.given_up is not None and signal.given_up >= GIVEN_UP_FRAMES
                and signal.given_up >= GIVEN_UP_SHARE * signal.sent
            ):
                other.append(self._item(
                    "frames-given-up", "Frames given up", [device_id],
                    f"Gave up on {int(signal.given_up)} of {int(signal.sent)} frames because the "
                    "channel stayed busy.", **signal.document(),
                ))
            share, usual_share = signal.error_share, normal.get("errorShare")
            if (
                share is not None and usual_share is not None and signal.errors >= MIN_RECEIVE_ERRORS
                and share >= USUAL_MULTIPLE * usual_share
            ):
                error_items.append(self._item(
                    "receive-errors", "More receive errors than usual", [device_id],
                    f"{100 * share:.1f}% of the frames it heard had errors; "
                    f"usually {100 * usual_share:.1f}%.",
                    usualShare=_rounded(usual_share, 4), **signal.document(),
                ))
        busy_devices = {item["devices"][0]["deviceId"] for item in busy_items}
        affected = busy_devices | {item["devices"][0]["deviceId"] for item in error_items}
        if len(affected) >= NETWORK_EVENT_DEVICES and len(affected) >= NETWORK_EVENT_SHARE * len(radio):
            return [self._item(
                "radio-busy", "The radio channel is busier than usual", affected,
                f"{len(affected)} of {len(radio)} compared devices report a busy or noisy channel.",
                network=True, affected=len(affected), compared=len(radio),
            ), *other], busy_devices
        return [*busy_items, *other, *error_items], busy_devices

    def _weak_link_items(
        self, check: _Check, weak: Iterable[tuple[str, str]], busy_devices: set[str],
    ) -> list[dict[str, Any]]:
        losses = self.losses(check)
        items = []
        for pair in weak:
            loss, sender, receiver = losses[pair]
            signal = self._signal(check, sender, receiver)
            if signal is not None and signal <= FAR_RSSI:
                cause, text = "far", "Too far apart, or blocked"
            elif sender in busy_devices:
                cause, text = "busy", "Busy or noisy channel near the sender"
            elif signal is not None and signal >= STRONG_RSSI:
                cause, text = "receiver", "Check the receiving device"
            else:
                cause, text = "unknown", "Cause not known"
            items.append({
                "key": ":".join(("weak-link", *pair)), "rule": "weak-link", "title": "Weak link",
                "summary": f"Lost {100 * loss:.0f}% of messages. {text}.",
                "devices": [self.device(sender), self.device(receiver)],
                "evidence": {
                    "messageLoss": round(loss, 4), "senderId": sender, "receiverId": receiver,
                    "signalDbm": signal, "cause": cause,
                },
            })
        return sorted(items, key=lambda item: (-item["evidence"]["messageLoss"], item["key"]))


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value)


def _pair(first: str, second: str) -> tuple[str, str]:
    return (first, second) if first <= second else (second, first)


def _radio(filename: str, restarted: bool, values: Mapping[str, float]) -> _Radio:
    sent = values[FRAMES_SENT]
    busy, errors, heard = (values.get(key) for key in (CHANNEL_BUSY, RECEIVE_ERRORS, FRAMES_HEARD))
    return _Radio(
        filename, restarted, sent, None if busy is None else 100 * busy / sent,
        values.get(FRAMES_GIVEN_UP), errors,
        errors / heard if errors is not None and heard else None,
    )


_REASONS: dict[str, Callable[[list[dict[str, Any]]], str]] = {
    "network-event": lambda items: (
        f"{items[0]['evidence']['changed']} of {items[0]['evidence']['compared']} devices "
        "changed partition"
    ),
    "split": lambda items: f"the network is split into {len(items[0]['evidence']['partitions'])} partitions",
    "offline": lambda items: (
        f"{len(items)} of {items[0]['evidence']['expectedDevices']} expected devices offline"
        if items[0]["severity"] == _PROBLEM else f"{_plural(len(items), 'device')} offline"
    ),
    "not-attached": lambda items: f"{_plural(len(items), 'device')} not attached",
    "parent-changes": lambda items: f"{_plural(len(items), 'device')} changing parent",
    "one-border-router": lambda items: "only one border router",
    "one-router": lambda items: "only one router",
    "critical-router": lambda items: _plural(len(items), "single point of failure",
                                             "single points of failure"),
    "critical-link": lambda items: _plural(len(items), "critical link"),
    "radio-busy": lambda items: "the radio channel is busier than usual",
    "channel-busy": lambda items: f"{_plural(len(items), 'device')} with a busy channel",
    "frames-given-up": lambda items: f"{_plural(len(items), 'device')} giving up frames",
    "receive-errors": lambda items: f"{_plural(len(items), 'device')} with receive errors",
}


def _reasons(items: list[dict[str, Any]]) -> list[str]:
    by_rule: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        by_rule.setdefault(item["rule"], []).append(item)
    return [reason(by_rule[rule]) for rule, reason in _REASONS.items() if rule in by_rule]


def _notes(history: HealthHistory, check: _Check, before: _Check | None,
           evaluation: _Evaluation, historical: bool) -> list[str]:
    notes = []
    if historical:
        notes.append("This is a past check, judged with today's rules and today's roster.")
    if not check.digests:
        notes.append("This check has no OTBR data.")
    elif not check.complete:
        notes.append("OTBR data was incomplete, so missing devices and single points of failure "
                     "could not be checked.")
    else:
        incomplete = [
            SOURCE_NAMES[source] for source in OTBR_SOURCES
            if source not in check.complete_sources
            and check.states.get(source) not in (None, "missing")
        ]
        if incomplete:
            notes.append(
                f"{incomplete[0]} data was incomplete. Offline devices were checked with "
                f"{SOURCE_NAMES[check.complete_sources[0]]}."
            )
        if not any(device.border_router for device in history.devices(check).values()):
            notes.append("No border router could be identified.")
    if check.backfilled:
        notes.append("Home Assistant availability was not stored for this check, so more devices "
                     "can be listed as offline.")
    elif not check.knows_ha and check.states.get("ha-matter-ws") not in (None, "missing"):
        notes.append("Home Assistant data was too old to confirm which devices are online.")
    if before is None:
        notes.append("Nothing to compare yet.")
        return notes
    notes.append(f"Parent and partition changes were compared for {evaluation.compared} of "
                 f"{evaluation.observed} devices.")
    radio = len(history.radio(check))
    notes.append(
        f"Radio counters were compared for {_plural(radio, 'device')}." if radio
        else "No device had radio counters to compare."
    )
    return notes


def _header(history: HealthHistory, check: _Check | None) -> dict[str, Any]:
    before = history.before(check) if check else None
    return {
        "schemaVersion": RESULT_VERSION, "networkId": history.network_id,
        "networkName": check.network_name if check else None,
        "check": check.document() if check else None,
        "comparedWith": before.document() if before else None,
    }


def network_health(
    history: HealthHistory, *, now: datetime, check_id: str | None = None,
) -> dict[str, Any]:
    """Return the rating, reasons, items and weak links for one check."""
    if not history.checks and check_id is None:
        return {
            **_header(history, None), "rating": "not-checked", "newItems": None,
            "headline": "Not checked: no health data yet", "items": [], "weakLinks": [],
            "notSeen": [], "notes": [], "radio": [],
        }
    check = history.find(check_id)
    before = history.before(check)
    evaluation = history.evaluate(check)
    known = history.evaluate(before).keys if before else None

    def flagged(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{**item, "new": None if known is None else item["key"] not in known}
                for item in items]

    items = flagged(evaluation.items)
    reasons = _reasons(items)
    new = None if known is None else sum(item["new"] for item in items)
    if not check.digests:
        rating, reasons = "not-checked", ["no OTBR data in this check"]
    elif check_id is None and now - check.at > MAX_CHECK_AGE:
        rating = "not-checked"
        reasons = [f"the newest OTBR data is {int((now - check.at).total_seconds() // 3600)} hours old"]
    elif any(item["severity"] == _PROBLEM for item in items):
        rating = "problem"
    elif items:
        rating = "needs-attention"
    elif not check.complete:
        # Nothing was found, but not everything could be checked.
        rating, reasons = "not-checked", ["OTBR data was incomplete"]
    else:
        rating, reasons = "good", ["nothing needs attention"]
    if new and rating in {"problem", "needs-attention"}:
        reasons.append(f"{new} new since last night")
    usual, during = history.usual(check), history.collection_radio(check)
    return {
        **_header(history, check), "rating": rating, "newItems": new,
        "headline": f"{_RATINGS[rating]}: {', '.join(reasons)}",
        "items": items, "weakLinks": flagged(evaluation.weak_links),
        "notSeen": history.named(evaluation.not_seen),
        "notes": _notes(history, check, before, evaluation, check is not history.checks[0]),
        "radio": [
            {
                **history.device(device_id), "sinceLastNight": signal.document(),
                "usual": _usual_document(usual.get(device_id, {})),
                "duringCollection": (
                    during[device_id].document() if device_id in during else None
                ),
            }
            for device_id, signal in sorted(history.radio(check).items())
        ],
    }


def _usual_document(usual: Mapping[str, float]) -> dict[str, Any]:
    return {
        "channelBusyPer100": _rounded(usual.get("busy")),
        "receiveErrorShare": _rounded(usual.get("errorShare"), 4),
    }


def device_health(
    history: HealthHistory, *, device_id: str, check_id: str | None = None,
) -> dict[str, Any] | None:
    """Return what one check stored about a device. Measurements carry no verdict."""
    device_id = history.current(device_id)
    check = history.find(check_id)
    device = history.devices(check).get(device_id)
    if device is None and device_id not in history.expected:
        return None
    device = device or _Device()
    evaluation = history.evaluate(check)

    def mine(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [item for item in items
                if any(entry["deviceId"] == device_id for entry in item["devices"])]

    seen = history.last_seen(check, device_id)
    parent = _parents(history, check).get(device_id)
    radio = history.radio(check).get(device_id)
    during = history.collection_radio(check).get(device_id)
    extras = history.ha_extras(check).get(device_id, {})
    result = {
        **_header(history, check), **history.device(device_id), "present": device.present,
        "lastSeenAt": seen.isoformat() if seen else None,
        "role": device.role, "state": device.state, "isBorderRouter": device.border_router,
        "partitionId": device.partition,
        "homeAssistant": {True: "available", False: "unavailable"}.get(device.available, "unknown"),
        "parent": history.device(parent) if parent else None,
        "items": mine(evaluation.items), "weakLinks": mine(evaluation.weak_links),
        "radio": {
            "sinceLastNight": radio.document() if radio else None,
            "usual": _usual_document(history.usual(check).get(device_id, {})),
            "duringCollection": during.document() if during else None,
            "retries": extras.get(RETRIES), "damagedFrames": extras.get(DAMAGED_FRAMES),
        },
    }
    return result | history.measurements(check, device_id)


def _role_class(role: str | None) -> str | None:
    value = (role or "").lower()
    if value in _ROUTER_ROLES:
        return "router"
    return "end device" if value in _CHILD_ROLES or value.endswith("enddevice") else None


def _parents(history: HealthHistory, check: _Check) -> dict[str, str]:
    claims: dict[str, set[str]] = {}
    for link in history.links(check):
        if link.kind == "parent-child":
            claims.setdefault(link.peer, set()).add(link.reporter)
    return {child: next(iter(found)) for child, found in claims.items() if len(found) == 1}


def network_changes(history: HealthHistory, *, check_id: str | None = None) -> dict[str, Any]:
    """Return what differs between one check and the night before."""
    names = ("appeared", "disappeared", "returned", "addressChanges", "parentChanges",
             "partitionChanges", "roleChanges", "weakLinks", "recoveredLinks")
    changes: dict[str, list[dict[str, Any]]] = {name: [] for name in names}
    check = history.find(check_id) if history.checks or check_id is not None else None
    before = history.before(check) if check else None
    document = {**_header(history, check), "changes": changes, "notes": []}
    if check is None or before is None:
        document["notes"].append("Nothing to compare yet." if check else "No health data yet.")
        return document
    old, new = history.devices(before), history.devices(check)
    was, now = history.present(before), history.present(check)

    def surely_absent(side: _Check, device_id: str) -> bool:
        in_ha = any(
            device_id in devices and devices[device_id].in_ha for devices in (old, new)
        )
        return side.complete and (side.knows_ha or not in_ha)

    seen_earlier = {
        device_id for item in history.checks if item.at < before.at
        for device_id in history.present(item)
    }
    for device in history.named(now - was):
        if surely_absent(before, device["deviceId"]):
            changes["returned" if device["deviceId"] in seen_earlier else "appeared"].append(device)
    changes["disappeared"] = [
        device for device in history.named(was - now) if surely_absent(check, device["deviceId"])
    ]
    old_parents, new_parents = _parents(history, before), _parents(history, check)
    partitions: dict[tuple[int, int], list[str]] = {}
    for device in history.named(was & now):
        device_id = device["deviceId"]
        first, last = old[device_id], new[device_id]
        if not first.addresses & last.addresses:
            changes["addressChanges"].append({
                **device, "from": sorted(first.addresses), "to": sorted(last.addresses),
            })
        parent, new_parent = old_parents.get(device_id), new_parents.get(device_id)
        if parent and new_parent and parent != new_parent:
            changes["parentChanges"].append({
                **device, "from": history.device(parent), "to": history.device(new_parent),
            })
        role, new_role = _role_class(first.role), _role_class(last.role)
        if role and new_role and role != new_role:
            changes["roleChanges"].append({**device, "from": role, "to": new_role})
        if None not in (first.partition, last.partition) and first.partition != last.partition:
            partitions.setdefault((first.partition, last.partition), []).append(device_id)
    changes["partitionChanges"] = [
        {"from": first, "to": last, "devices": history.named(members)}
        for (first, last), members in sorted(partitions.items())
    ]
    weak_before, weak_now = history.weak_pairs(before), history.weak_pairs(check)
    losses = history.losses(check)
    changes["weakLinks"] = [
        {"devices": [history.device(item) for item in pair], "messageLoss": round(losses[pair][0], 4)}
        for pair in sorted(weak_now - weak_before)
    ]
    changes["recoveredLinks"] = [
        {"devices": [history.device(item) for item in pair], "messageLoss": round(losses[pair][0], 4)}
        for pair in sorted(weak_before - weak_now)
        if pair in losses and losses[pair][0] < WEAK_LINK_LOSS
    ]
    if not (check.complete and before.complete):
        document["notes"].append(
            "OTBR data was incomplete, so devices that appeared or disappeared may not be listed."
        )
    elif not (check.knows_ha and before.knows_ha):
        document["notes"].append(
            "Home Assistant availability is missing from one of the checks, so some devices that "
            "appeared or disappeared may not be listed."
        )
    return document
