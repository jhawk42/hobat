"""Rules that turn stored health facts into one network result."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from td_const import (
    HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME as HA_DEVICES,
    HA_MATTER_WS_DIAGNOSTICS_FETCH_ALL_FILENAME as HA,
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME as CLI,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME as REST,
)
from td_health_checks import COUNTER_FILES
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_read import HealthUnavailableError, TDHealthReadService
from td_health_result import (
    HealthHistory, HealthResultError, device_health, network_changes, network_health,
)
from td_health_sqlite import SQLiteHealthStore
from test_td_health_migrations import _create_schema_fixture


NETWORK = "extpan:1234567890abcdef"
START = datetime(2026, 1, 1, tzinfo=timezone.utc)
NIGHTS = Path(__file__).parent / "fixtures" / "health_nights.json"


def device(number: int) -> str:
    return f"extaddr:{number + 1:016x}"


class Network:
    """Write stored facts directly, one night at a time."""

    def __init__(self, path: Path):
        self.path = path
        SQLiteHealthStore(path)
        self.previous: dict[str, str] = {}

    def write(self, *statements) -> None:
        with closing(sqlite3.connect(self.path)) as connection, connection:
            for sql, rows in statements:
                connection.executemany(sql, rows)

    def expect(self, *numbers, since=None, state="expected") -> None:
        self.write((
            """INSERT OR REPLACE INTO expected_devices(network_id, device_id, roster_state, expected_since)
               VALUES (?, ?, ?, ?)""",
            [(NETWORK, device(number), state, since and since.isoformat()) for number in numbers],
        ))

    def night(
        self, day: float, seen=(), *, roles=None, states=None, border_routers=(0, 1),
        partitions=None, available=None, ha_listed=(), parents=None, moves=None, radio=None,
        links=(), edges=None, children=(), cli="complete", rest=None, ha="complete",
        digests=None, ha_time=None, backfilled=False, source=CLI, reported_by=CLI, prefix="",
    ) -> str:
        """Store one check. By default OTBR CLI is complete and routers 0 to 2 form a ring."""
        at = START + timedelta(days=day)
        check = f"{prefix}check-{day}-{(digests or {}).get('ha', '')}"
        available = available or {}
        roles = {0: "router", 1: "router", 2: "router"} if roles is None else roles
        edges = [(0, 1), (1, 2), (0, 2)] if edges is None else edges
        digests = {"cli": f"cli-{day}", "rest": f"rest-{day}", "ha": f"ha-{day}", **(digests or {})}
        files = [
            (name, digest, time) for name, digest, state, time in (
                (CLI, digests["cli"], cli, at), (REST, digests["rest"], rest, at),
                (HA_DEVICES, digests["ha"], ha, ha_time or at), (HA, digests["ha"], ha, ha_time or at),
            ) if state
        ]
        everyone = {*seen, *available, *ha_listed}
        linked = {number for pair in (*edges, *children, *(link[:2] for link in links)) for number in pair}
        metrics = [
            (check, device(number), metric, value, "count", source)
            for metric, values in (("parentChanges", parents), ("partitionIdChanges", moves))
            for number, value in (values or {}).items()
        ] + [
            (check, device(number), metric, value, "count", source)
            for number, values in (radio or {}).items()
            for metric, value in zip(
                ("macFramesSent", "macChannelBusy", "macFramesGivenUp", "macReceiveErrors", "macFramesHeard"),
                values,
            )
        ]
        numbers = everyone | linked | {
            number for group in (parents, moves, radio) for number in (group or {})
        }
        relations = {
            **{(a, b): ("router-neighbor", None, None, CLI) for a, b in edges},
            **{(a, b): ("parent-child", None, None, CLI) for a, b in children},
            **{link[:2]: ("router-neighbor", link[2], link[3], link[4] if len(link) > 4 else CLI)
               for link in links},
        }
        self.write(
            ("INSERT INTO observations VALUES (?, 'multi-source', 'multi_source_unified', ?, 'Home', ?, ?, "
             "'degraded', ?)", [(check, NETWORK, at.isoformat(), at.isoformat(), check)]),
            ("""INSERT INTO observation_sources(observation_id, filename, digest, kind, state,
                source_observed_at) VALUES (?, ?, ?, 'final', 'valid', ?)""",
             [(check, name, digest, time.isoformat()) for name, digest, time in files]),
            ("INSERT INTO check_sources VALUES (?, ?, ?, ?)",
             [(check, name, state or "missing", backfilled) for name, state in
              (("otbr-cli", cli), ("otbr-restapi", rest), ("ha-matter-ws", ha))]),
            ("INSERT OR IGNORE INTO devices VALUES (?, ?)",
             [(device(number), device(number)[8:]) for number in numbers]),
            ("INSERT INTO device_samples VALUES (?, ?, ?, ?, ?, ?)", [
                (check, device(number), roles.get(number, "child"), (states or {}).get(number),
                 number in border_routers, json.dumps(
                     [reported_by] * (number in seen)
                     + [HA_DEVICES] * (number in available or number in ha_listed)))
                for number in sorted(everyone)
            ]),
            ("INSERT INTO check_devices VALUES (?, ?, ?, ?)", [
                (check, device(number), (partitions or {}).get(number), available.get(number))
                for number in sorted(everyone)
            ]),
            ("INSERT INTO metric_samples(observation_id, device_id, metric, value, unit, source_file) "
             "VALUES (?, ?, ?, ?, ?, ?)", metrics),
            ("INSERT OR IGNORE INTO relationships VALUES (?, ?, ?)",
             [(f"{a}>{b}", device(a), device(b)) for a, b in relations]),
            ("""INSERT INTO relationship_samples(observation_id, relationship_id, relationship_type,
                message_error_rate, average_rssi, source_files_json) VALUES (?, ?, ?, ?, ?, ?)""",
             [(check, f"{a}>{b}", kind, loss, rssi, json.dumps([name]))
              for (a, b), (kind, loss, rssi, name) in relations.items()]),
        )
        return check

    def _read(self, function, **options):
        with closing(sqlite3.connect(self.path)) as connection:
            return function(HealthHistory(connection, NETWORK, previous=self.previous), **options)

    def result(self, check_id=None, *, now=None) -> dict:
        with closing(sqlite3.connect(self.path)) as connection:
            newest = connection.execute("SELECT MAX(observed_at) FROM observations").fetchone()[0]
        return self._read(
            network_health, check_id=check_id, now=now or datetime.fromisoformat(newest),
        )

    def changes(self, check_id=None) -> dict:
        return self._read(network_changes, check_id=check_id)


@pytest.fixture
def network(tmp_path) -> Network:
    return Network(tmp_path / "health.db")


ROUTERS = (0, 1, 2)


def rules(result: dict) -> Counter:
    return Counter(item["rule"] for item in result["items"])


def device_ids(items: list[dict]) -> set[str]:
    return {entry["deviceId"] for item in items for entry in item.get("devices", [item])}


# Stored nights


EXPECTED_NIGHTS = {
    # night: (rating, changed parent, partition changes, compared, weak links)
    "2026-12-14": ("needs-attention", 2, 0, 24, 4), "2026-12-15": ("needs-attention", 2, 0, 19, 3),
    "2026-12-16": ("needs-attention", 0, 0, 24, 4), "2026-12-17": ("needs-attention", 0, 0, 25, 4),
    "2026-12-18": ("needs-attention", 0, 0, 25, 4), "2026-12-19": ("needs-attention", 0, 0, 25, 4),
    "2026-12-20": ("needs-attention", 0, 1, 25, 5), "2026-12-21": ("needs-attention", 2, 1, 25, 6),
    "2026-12-22": ("needs-attention", 0, 0, 25, 5), "2026-12-23": ("problem", 3, 12, 19, 3),
}


def test_stored_nights_give_the_planned_results(network):
    data = json.loads(NIGHTS.read_text())
    network.previous = {device(old): device(new) for old, new in data["previous"]}
    network.write((
        "INSERT INTO expected_devices(network_id, device_id, expected_since) VALUES (?, ?, ?)",
        [(NETWORK, device(number), since) for number, since in data["expected"]],
    ))
    checks = {}
    for night in data["nights"]:
        newest = night is data["nights"][-1]
        day = (datetime.fromisoformat(night["at"]) - START) / timedelta(days=1)
        links = {}
        for reporter, peer, loss, signal, reverse in night["loss"]:
            links[reporter, peer] = (reporter, peer, loss, signal)
            links.setdefault((peer, reporter), (peer, reporter, None, reverse))
        groups = night["devices"]
        check = network.night(
            day, [number for group in groups.values() for number in group],
            roles={number: "router" for number in groups["r"] + groups["rb"]},
            border_routers=groups["rb"] + groups["cb"], links=links.values(), edges=night["edges"],
            available=dict(data["haAvailableNewest"]) if newest else None, rest="degraded",
            backfilled=not newest,
        )
        network.write((
            """INSERT INTO metric_samples(observation_id, device_id, metric, value, unit, source_file)
               VALUES (?, ?, ?, ?, 'count', ?)""",
            [(check, device(number), metric, value, COUNTER_FILES[file])
             for number, file, parents, moves in night["counters"]
             for metric, value in (("parentChanges", parents), ("partitionIdChanges", moves))],
        ), (
            """INSERT OR IGNORE INTO observation_sources(observation_id, filename, digest, kind, state,
               source_observed_at) VALUES (?, ?, 'other', 'final', 'valid', ?)""",
            [(check, name, night["at"]) for name in COUNTER_FILES],
        ))
        checks[night["at"][:10]] = check

    for night, expected in EXPECTED_NIGHTS.items():
        result = network.result(checks[night])
        found = rules(result)
        event = next((item["evidence"] for item in result["items"] if item["rule"] == "network-event"), None)
        assert (result["rating"], found["parent-changes"], len(result["weakLinks"])) == (
            expected[0], expected[1], expected[4],
        ), night
        assert f"compared for {expected[3]} of" in " ".join(result["notes"]), night
        assert (event and (event["changed"], event["compared"])) == (
            expected[2:4] if expected[2] > 1 else None
        ), night
        assert found["offline"] == (2 if night == "2026-12-23" else 4), night
        assert not {"split", "critical-router", "critical-link", "one-router"} & found.keys(), night

    newest = network.result()
    assert len(newest["items"]) + len(newest["weakLinks"]) == 9
    first = network.result(checks["2026-12-13"])
    assert first["rating"] == "good" and first["newItems"] is None
    assert "Nothing to compare yet." in first["notes"]


# Rules 1 to 3


def test_offline_needs_two_complete_checks_in_a_row(network):
    network.expect(*range(10))
    network.night(0, range(10))
    network.night(1, range(9))
    first = network.result()
    assert first["rating"] == "good"
    assert device_ids(first["notSeen"]) == {device(9)}

    network.night(2, range(9))
    second = network.result()
    assert second["headline"] == "Needs attention: 1 device offline, 1 new since last night"
    assert device_ids(second["items"]) == {device(9)}
    assert second["items"][0]["evidence"]["lastSeenAt"] == START.isoformat()
    assert second["notSeen"] == []

    network.night(3, range(10))
    assert network.result()["rating"] == "good"


@pytest.mark.parametrize(("middle", "offline"), [((), True), ((9,), False)])
def test_incomplete_check_proves_presence_but_never_absence(network, middle, offline):
    network.expect(*ROUTERS, 9)
    network.night(0, ROUTERS)
    network.night(1, (*ROUTERS, *middle), cli="partial")
    assert rules(network.result())["offline"] == 0
    network.night(2, ROUTERS)
    assert bool(rules(network.result())["offline"]) is offline


def test_device_is_not_absent_before_it_was_expected(network):
    network.expect(8, since=START + timedelta(days=0.5))
    network.expect(9, since=START - timedelta(days=1))
    network.night(0, ROUTERS)
    network.night(1, ROUTERS)
    result = network.result()
    assert device_ids(result["items"]) == {device(9)}
    assert device_ids(result["notSeen"]) == {device(8)}


@pytest.mark.parametrize("state", ["retired", "intentionally-offline", "intermittent"])
def test_only_expected_devices_can_be_offline_and_the_roster_applies_at_once(network, state):
    network.expect(9)
    network.night(0, ROUTERS)
    network.night(1, ROUTERS)
    assert rules(network.result())["offline"] == 1
    network.expect(9, state=state)
    assert network.result()["rating"] == "good"


def test_home_assistant_prevents_but_never_causes_offline(network):
    network.expect(7, 8, 9)
    for day in (0, 1):
        network.night(day, (*ROUTERS, 7), available={7: False, 8: True, 9: False})
    result = network.result()
    assert device_ids(result["items"]) == {device(9)}
    assert result["items"][0]["evidence"]["homeAssistant"] == "unavailable"


def test_old_home_assistant_list_cannot_vouch_for_a_device(network):
    network.expect(8)
    for day in (0, 1):
        network.night(day, ROUTERS, available={8: True}, ha_time=START - timedelta(days=3))
    result = network.result()
    assert rules(result)["offline"] == 1
    assert "Home Assistant data was too old to confirm which devices are online." in result["notes"]


def test_checks_that_share_otbr_diagnostics_count_once(network):
    network.expect(9)
    network.night(0, ROUTERS)
    # Only Home Assistant, or only an incomplete OTBR REST reading, is newer.
    network.night(0.01, ROUTERS, digests={"cli": "cli-0", "ha": "newer"})
    network.night(0.02, ROUTERS, digests={"cli": "cli-0"}, rest="degraded")
    result = network.result()
    assert rules(result)["offline"] == 0
    assert device_ids(result["notSeen"]) == {device(9)}
    assert result["comparedWith"] is None


@pytest.mark.parametrize(("missing", "rating"), [(3, "needs-attention"), (4, "problem")])
def test_many_offline_devices_are_a_problem_above_fifteen_percent(network, missing, rating):
    network.expect(*range(20))
    for day in (0, 1):
        network.night(day, range(20 - missing))
    result = network.result()
    assert result["rating"] == rating
    assert rules(result) == {"offline": missing}
    if rating == "problem":
        assert result["headline"].startswith("Problem: 4 of 20 expected devices offline")


# Rules 4 to 7


@pytest.mark.parametrize("state", ["Detached", "disabled", "orphaned", "attached"])
def test_device_reporting_no_attachment_needs_attention(network, state):
    network.night(0, (*ROUTERS, 5), states={5: state})
    assert rules(network.result())["not-attached"] == (state != "attached")


@pytest.mark.parametrize(("before", "after", "count"), [
    (5, 6, 0), (5, 7, 2), (5, 5, 0), (5, 1, 0), (5, 2, 2),
])
def test_parent_changes_since_last_night(network, before, after, count):
    network.night(0, (*ROUTERS, 5), parents={5: before}, moves={5: 0})
    assert rules(network.result())["parent-changes"] == 0
    network.night(1, (*ROUTERS, 5), parents={5: after}, moves={5: 0})
    items = [item for item in network.result()["items"] if item["rule"] == "parent-changes"]
    assert [item["evidence"]["parentChanges"] for item in items] == ([count] if count else [])


def test_last_night_is_at_least_twelve_hours_older(network):
    network.night(0, (*ROUTERS, 5), parents={5: 1}, moves={5: 0})
    network.night(0.9, (*ROUTERS, 5), parents={5: 4}, moves={5: 0})
    check = network.night(1, (*ROUTERS, 5), parents={5: 4}, moves={5: 0})
    result = network.result(check)
    assert result["comparedWith"]["collectedAt"] == START.isoformat()
    assert rules(result)["parent-changes"] == 1


@pytest.mark.parametrize(("changed", "compared", "event"), [
    (3, 12, True), (3, 13, False), (2, 4, False),
])
def test_partition_changes_are_one_network_event(network, changed, compared, event):
    devices = range(compared)
    network.night(0, devices, parents=dict.fromkeys(devices, 0), moves=dict.fromkeys(devices, 0))
    network.night(1, devices, parents=dict.fromkeys(devices, 0),
                  moves={number: int(number < changed) for number in devices})
    result = network.result()
    assert result["rating"] == ("problem" if event else "good")
    assert [len(item["devices"]) for item in result["items"]] == ([changed] if event else [])


@pytest.mark.parametrize(("smaller", "rating"), [(0, "good"), (1, "needs-attention"), (2, "problem")])
def test_split_network(network, smaller, rating):
    network.night(0, range(4), partitions={number: 8 if number < smaller else 7 for number in range(4)})
    result = network.result()
    assert result["rating"] == rating
    assert device_ids(result["items"]) == {device(number) for number in range(smaller)}


# Rule 8


@pytest.mark.parametrize(("roles", "border_routers", "edges", "expected"), [
    ((0, 1, 2), (0, 1), [(0, 1), (1, 2), (0, 2)], {}),
    ((0, 1, 2), (0,), [(0, 1), (1, 2), (0, 2)], {"one-border-router": 1}),
    ((0,), (0, 5), [], {"one-router": 1}),
    ((0, 1, 2), (0, 1), [(0, 1), (1, 2)], {"critical-router": 1}),
    ((0, 1), (0, 1), [(0, 1)], {"critical-link": 1}),
])
def test_single_points_of_failure(network, roles, border_routers, edges, expected):
    seen = (*ROUTERS, 5)
    options = dict(roles=dict.fromkeys(roles, "router"), border_routers=border_routers, edges=edges)
    check = network.night(0, seen, **options)
    assert rules(network.result(check)) == expected
    # Missing data cannot prove that something is the only one.
    check = network.night(1, seen, cli="partial", **options)
    assert rules(network.result(check)) == {}


def test_border_router_role_counts_as_a_router(network):
    network.night(0, ROUTERS, roles={0: "border router", 1: "router"}, edges=[])
    assert rules(network.result())["one-router"] == 0


# Rule 9


@pytest.mark.parametrize(("before", "after", "weak"), [
    (0.05, 0.05, True), (0.049, 0.2, False), (0.2, 0.049, False), (None, 0.2, False),
])
def test_weak_link_needs_two_nights_and_never_lowers_the_rating(network, before, after, weak):
    # The other direction is healthy; the higher loss counts, once per pair.
    network.night(0, ROUTERS, links=[(0, 1, before, -70), (1, 0, 0.01, -70)])
    check = network.night(1, ROUTERS, links=[(0, 1, 0.01, -70), (1, 0, after, -70)])
    result = network.result(check)
    assert result["rating"] == "good"
    assert len(result["weakLinks"]) == weak


def test_old_home_assistant_loss_is_ignored(network):
    for day in (0, 1):
        network.night(day, ROUTERS, links=[(0, 1, 1.0, -70, HA)], backfilled=True)
    assert network.result()["weakLinks"] == []
    for day in (2, 3):
        network.night(day, ROUTERS, links=[(0, 1, 0.06, -70, HA)])
    assert len(network.result()["weakLinks"]) == 1


@pytest.mark.parametrize(("heard", "busy", "cause"), [
    (-90, True, "far"), (-70, True, "busy"), (-80, False, "receiver"), (-81, False, "unknown"),
    (None, False, "unknown"),
])
def test_likely_cause_uses_the_signal_the_receiver_hears(network, heard, busy, cause):
    # The sender's own reading of the receiver differs, and is only a fallback.
    links = [(0, 1, 0.1, None if heard is None else -60), (1, 0, 0.0, heard)]
    network.night(0, ROUTERS, links=links, radio={0: (0, 0, 0, 0, 0)})
    network.night(1, ROUTERS, links=links, radio={0: (100, 10 if busy else 0, 0, 0, 100)})
    link, = network.result()["weakLinks"]
    assert link["evidence"]["cause"] == cause
    assert link["evidence"]["senderId"] == device(0)


# Rules 10 to 12


def radio_nights(network, *nights, source=CLI):
    """Store running totals for one device from (sent, busy, given up, errors, heard) per night."""
    totals = (0,) * 5
    network.night(0, ROUTERS, radio={1: totals}, source=source)
    for day, values in enumerate(nights, 1):
        totals = tuple(total + value for total, value in zip(totals, values))
        network.night(day, ROUTERS, radio={1: totals}, source=source)
    return network.result()


@pytest.mark.parametrize(("night", "rule"), [
    ((100, 10, 0, 0, 0), "channel-busy"), ((100, 9, 0, 0, 0), None), ((99, 99, 99, 0, 0), None),
    ((1000, 0, 10, 0, 0), "frames-given-up"), ((1001, 0, 10, 0, 0), None),
    ((100, 0, 9, 0, 0), None), ((100, 0, 0, 5000, 10000), None),
])
def test_fixed_radio_limits(network, night, rule):
    result = radio_nights(network, night)
    assert rules(result) == ({rule: 1} if rule else {})
    assert result["rating"] == ("needs-attention" if rule else "good")


@pytest.mark.parametrize(("usual", "nights", "last", "rule"), [
    ((1000, 15, 0, 0, 0), 3, (1000, 30, 0, 0, 0), "channel-busy"),
    ((1000, 15, 0, 0, 0), 2, (1000, 30, 0, 0, 0), None),
    ((1000, 16, 0, 0, 0), 3, (1000, 30, 0, 0, 0), None),
    ((1000, 10, 0, 0, 0), 3, (1000, 29, 0, 0, 0), None),
    ((1000, 0, 0, 100, 10000), 3, (1000, 0, 0, 1000, 50000), "receive-errors"),
    ((1000, 0, 0, 100, 10000), 3, (1000, 0, 0, 999, 49950), None),
    ((1000, 0, 0, 100, 10000), 3, (1000, 0, 0, 1000, 50001), None),
    ((1000, 0, 0, 100, 10000), 2, (1000, 0, 0, 1000, 50000), None),
])
def test_radio_compared_with_the_usual_level(network, usual, nights, last, rule):
    assert rules(radio_nights(network, *[usual] * nights, last)) == ({rule: 1} if rule else {})


def test_radio_counters_restart_together(network):
    # Channel busy did not fall, but frames sent did, so every counter starts from zero.
    network.night(0, ROUTERS, radio={1: (5000, 20, 0, 0, 0)})
    network.night(1, ROUTERS, radio={1: (200, 30, 0, 0, 0)})
    result = network.result()
    assert rules(result) == {"channel-busy": 1}
    signal = result["radio"][0]["sinceLastNight"]
    assert (signal["restarted"], signal["framesSent"], signal["channelBusyPer100"]) == (True, 200, 15.0)


@pytest.mark.parametrize(("affected", "compared", "network_item"), [
    (3, 12, True), (3, 13, False), (2, 4, False),
])
def test_busy_channel_across_the_network_is_one_item(network, affected, compared, network_item):
    devices = range(compared)
    network.night(0, devices, radio=dict.fromkeys(devices, (0,) * 5))
    network.night(1, devices, radio={
        number: (100, 50 if number < affected else 0, 0, 0, 100) for number in devices
    })
    result = network.result()
    assert rules(result) == ({"radio-busy": 1} if network_item else {"channel-busy": affected})
    assert result["rating"] == "needs-attention"


def test_repeated_home_assistant_counters_are_not_compared(network):
    counters = dict(parents={1: 5}, moves={1: 0})
    network.night(0, ROUTERS, source=HA, radio={1: (500, 0, 0, 0, 0)}, **counters)
    network.night(1, ROUTERS, source=HA, radio={1: (500, 0, 0, 0, 0)}, **counters)
    assert "compared for 0 of 3 devices" in " ".join(network.result()["notes"])
    network.night(2, ROUTERS, source=HA, radio={1: (900, 0, 0, 0, 0)}, **counters)
    result = network.result()
    assert "compared for 1 of 3 devices" in " ".join(result["notes"])
    # Zero can mean the device does not support the counter.
    assert result["radio"][0]["sinceLastNight"]["channelBusyPer100"] is None


def test_counters_are_not_compared_across_sources_or_addresses(network):
    network.night(0, ROUTERS, parents={1: 0}, moves={1: 0}, rest="complete", source=REST)
    network.night(1, ROUTERS, parents={1: 9}, moves={1: 0})
    assert rules(network.result())["parent-changes"] == 0
    network.previous = {device(1): device(6)}
    network.night(2, (0, 2, 6), parents={6: 20}, moves={6: 0})
    assert rules(network.result())["parent-changes"] == 0


# Rating


def test_rating_needs_recent_complete_otbr_data(network):
    first = network.night(0, ROUTERS)
    assert network.result(now=START + timedelta(hours=36))["rating"] == "good"
    late = network.result(now=START + timedelta(hours=37))
    assert late["headline"] == "Not checked: the newest OTBR data is 37 hours old"
    # A night opened on purpose is judged as it was.
    assert network.result(first, now=START + timedelta(days=9))["rating"] == "good"

    network.night(1, ROUTERS, cli="degraded", rest="partial")
    assert network.result()["headline"] == "Not checked: OTBR data was incomplete"
    network.night(2, (), cli=None, available={0: True})
    assert network.result()["headline"] == "Not checked: no OTBR data in this check"
    past = network.result(first)
    assert past["notes"][0] == "This is a past check, judged with today's rules and today's roster."


def test_rest_alone_can_complete_a_check(network):
    network.expect(9)
    for day in (0, 1):
        network.night(day, ROUTERS, cli=None, rest="complete", reported_by=REST)
    assert rules(network.result())["offline"] == 1


def test_no_checks_and_unknown_check(network):
    with closing(sqlite3.connect(network.path)) as connection:
        history = HealthHistory(connection, NETWORK)
        assert network_health(history, now=START)["rating"] == "not-checked"
        assert network_changes(history)["check"] is None
        with pytest.raises(HealthResultError):
            network_health(history, now=START, check_id="missing")


def test_repeated_reads_agree_and_a_change_of_address_keeps_the_device(network):
    network.expect(6)
    network.previous = {device(5): device(6)}
    network.night(0, (*ROUTERS, 5), parents={1: 0, 2: 0}, moves={1: 0, 2: 0})
    network.night(1, (*ROUTERS, 6), parents={1: 4, 2: 3}, moves={1: 0, 2: 0})
    before = network.path.read_bytes()
    assert network.result() == network.result()
    assert network.path.read_bytes() == before
    assert rules(network.result("check-0-"))["offline"] == 0
    changes = network.changes()["changes"]
    assert [(item["deviceId"], item["from"], item["to"]) for item in changes["addressChanges"]] == [
        (device(6), [device(5)], [device(6)]),
    ]
    assert not changes["appeared"] and not changes["disappeared"]


# What changed


def test_changes_since_last_night(network):
    network.night(0, (*ROUTERS, 4, 5))
    network.night(1, (*ROUTERS, 4, 6), children=[(0, 4)], partitions={0: 7, 1: 7},
                  links=[(0, 1, 0.2, -70), (1, 2, 0.2, -70)])
    network.night(2, (*ROUTERS, 4, 6), links=[(0, 1, 0.2, -70), (1, 2, 0.2, -70)], children=[(0, 4)],
                  partitions={0: 7, 1: 7})
    network.night(3, (*ROUTERS, 4, 5, 8), children=[(1, 4)], partitions={0: 9, 1: 9},
                  roles={0: "router", 1: "border router", 2: "child"},
                  links=[(0, 1, 0.01, -70), (0, 2, 0.3, -70)])
    network.night(4, (*ROUTERS, 4, 5, 8), links=[(0, 2, 0.3, -70)])
    changes = network.changes("check-3-")["changes"]
    assert {key: device_ids(value) for key, value in changes.items() if value} == {
        "appeared": {device(8)}, "returned": {device(5)}, "disappeared": {device(6)},
        "parentChanges": {device(4)}, "partitionChanges": {device(0), device(1)},
        "roleChanges": {device(2)}, "recoveredLinks": {device(0), device(1)},
    }
    assert changes["parentChanges"][0]["to"]["deviceId"] == device(1)
    assert device_ids(network.changes()["changes"]["weakLinks"]) == {device(0), device(2)}


@pytest.mark.parametrize("options", [
    {"cli": "partial"}, {"backfilled": True}, {"ha": None},
])
def test_unknown_presence_is_not_reported_as_a_change(network, options):
    network.night(0, ROUTERS, ha_listed=(7,), **options)
    network.night(1, ROUTERS, available={7: True})
    document = network.changes()
    assert not any(document["changes"].values())
    assert document["notes"]


def test_replaced_check_still_opens(network):
    old = network.night(0, ROUTERS)
    new = network.night(0.01, ROUTERS, digests={"cli": "cli-0", "ha": "newer"})
    assert network.result(old)["check"]["checkId"] == new


def test_device_health_reports_measurements_without_a_verdict(network):
    network.expect(9)
    network.previous = {device(7): device(1)}
    network.night(0, ROUTERS, radio={1: (0,) * 5}, rest="complete", links=[(0, 1, 0.1, -75)])
    check = network.night(
        1, ROUTERS, radio={1: (500, 60, 0, 0, 0)}, rest="complete", links=[(0, 1, 0.1, -75)],
        children=[(1, 5)], available={1: True}, partitions={1: 7},
    )
    network.write(
        ("INSERT INTO metric_samples(observation_id, device_id, metric, value, unit, source_file) "
         "VALUES (?, ?, ?, ?, 'count', ?)", [
             (item, device(1), metric, value, source) for item, metric, value, source in (
                 ("check-0-", "macFramesSent", 100, HA), ("check-0-", "macRetries", 5, HA),
                 ("check-0-", "macDamagedFrames", 0, HA), (check, "macFramesSent", 900, HA),
                 (check, "macRetries", 45, HA), (check, "macDamagedFrames", 0, HA),
                 (check, "macFramesSent", 560, REST), (check, "macChannelBusy", 90, REST),
                 (check, "routerRolePercent", 88, CLI), (check, "diagnosticTimeout", 1, REST),
             )
         ]),
    )
    result = network._read(device_health, device_id=device(7))
    assert result["deviceId"] == device(1) and result["present"] is True
    assert (result["homeAssistant"], result["partitionId"]) == ("available", 7)
    assert [item["rule"] for item in result["items"]] == ["channel-busy"]
    assert len(result["weakLinks"]) == 1
    radio = result["radio"]
    assert radio["sinceLastNight"]["channelBusyPer100"] == 12.0
    assert radio["duringCollection"]["channelBusyPer100"] == 50.0
    # Zero damaged frames can mean the device does not report them.
    assert (radio["retries"], radio["damagedFrames"]) == (40, None)
    assert {(link["kind"], link["reporter"]["deviceId"], link["signalDbm"]) for link in result["links"]} == {
        ("router-neighbor", device(0), -75.0), ("router-neighbor", device(1), None),
        ("parent-child", device(1), None),
    }
    assert (result["routerRolePercent"], result["diagnosticTimeouts"]) == (88.0, [REST])
    child = network._read(device_health, device_id=device(5))
    assert child is None
    absent = network._read(device_health, device_id=device(9))
    assert absent["present"] is False and [item["rule"] for item in absent["items"]] == ["offline"]


def test_read_service_names_devices_and_requires_the_upgrade(tmp_path):
    network = Network(tmp_path / HOBAT_DATABASE_FILENAME)
    network.expect(8, 9)
    for day in (0, 1):
        network.night(day, ROUTERS)
    (tmp_path / "td-static-extaddr-device-label.json").write_text(json.dumps([
        {"extAddress": device(9)[8:], "deviceLabel": "Hall sensor"},
    ]))
    service = TDHealthReadService(tmp_path)
    result = service.health(network_id=NETWORK, now=START + timedelta(days=1))
    assert [item["devices"][0]["name"] for item in result["items"] if item["rule"] == "offline"] == [
        "…00000009", "Hall sensor",
    ]
    old = tmp_path / "old"
    old.mkdir()
    _create_schema_fixture(old / HOBAT_DATABASE_FILENAME, 11)
    with pytest.raises(HealthUnavailableError, match="health migrate --apply"):
        TDHealthReadService(old).health(network_id=NETWORK)
