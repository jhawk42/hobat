import hashlib
import json
import os
from datetime import datetime, timedelta, timezone

import pytest

from device_label import MapBusyError, _map_lock, _object_spans, upsert_device_label
from td_const import (
    EVE_NATIVE_LAYOUT_FILENAME, EXTADDR_DEVICE_LABEL_MAP_FILENAME, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME,
    MDNS_SCOPES_BR_FILENAME, MDNS_SCOPES_HAP_FILENAME, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME, OTBR_CLI_THREAD_NETWORK_INFO_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME,
    THREAD_TOOLS_DIAGNOSTICS_FILENAME, THREAD_WATCH_DEVICES_FILENAME,
)
from td_dataset_catalog import load_dataset_catalog
from td_device_label_maintenance import OwnershipError, maintain, save_label
from td_device_label_sources import SOURCE_FILES
from util_data import network_scope_path


PAN = "1234567890abcdef"
NETWORK = f"extpan:{PAN}"
NOW = datetime(2026, 11, 18, 12, 0, tzinfo=timezone.utc)
EARLIER = NOW - timedelta(hours=1)
ADDR, OTHER, THIRD = "1" * 16, "2" * 16, "3" * 16
EUI, EUI2 = "a" * 16, "b" * 16
IP, IP2 = "fd00::1:2:3:4", "fd00::1:2:3:5"


def _write(directory, name, data):
    path = directory / name
    path.write_text(json.dumps(data), encoding="utf-8")
    os.utime(path, (NOW.timestamp(), NOW.timestamp()))
    return path


def _map(directory, *rows):
    path = directory / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    path.write_text(json.dumps(rows, indent=4), encoding="utf-8")
    return path


def _cli(directory, *rows, name=OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME):
    """Write (address, eui, time, ips) diagnostic rows."""
    result = []
    for address, eui, observed, *ips in rows:
        result.append({"extAddress": address, "capturedAtIso": observed.isoformat(),
                       "ipv6Addresses": ips, **({"eui": eui} if eui else {})})
    return _write(directory, name, result)


def _scope(path, *, pan=PAN, digest=None):
    network_scope_path(path).write_text(json.dumps({
        "provenance": "observed", "extPanId": pan,
        "snapshotSha256": digest or hashlib.sha256(path.read_bytes()).hexdigest(),
    }), encoding="utf-8")


def _router(address, name, **changes):
    return {"scope": "_meshcop._udp.local.", "event": "update", "extAddress": address, "extPanId": PAN,
            "name": f"{name}._meshcop._udp.local.", "capturedAtIso": NOW.isoformat(), **changes}


def _matter(address, *, label=None, vendor="Acme", model="Sensor", **changes):
    return {"thread": {"extAddress": address, "extendedPanId": PAN}, "available": True,
            "sourceObservedAt": NOW.isoformat(),
            "matter": {"rawNodeLabel": label, "vendorName": vendor, "vendorModel": model}, **changes}


def _watch(address, name, **changes):
    return {"extAddress": address, "deviceLabel": name,
            "threadWatch": {"last_seen": NOW.timestamp(), "rotated_to": None, **changes}}


def _run(directory, **kwargs):
    kwargs.setdefault("clock", lambda: NOW)
    return maintain(directory, network=NETWORK, **kwargs)


def _rows(directory):
    return json.loads((directory / EXTADDR_DEVICE_LABEL_MAP_FILENAME).read_bytes())


def _actions(result):
    return {item["newExtAddress"]: (item["action"], item["reason"]) for item in result["decisions"]}


def _source(result, name):
    return next(source for source in result["sources"] if source["file"] == name)


def test_source_files_are_catalog_datasets():
    files = {name for dataset in load_dataset_catalog()["datasets"] for name in dataset["files"]}
    assert set(SOURCE_FILES) - files <= {OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME}


# Following a device by EUI


@pytest.mark.parametrize("history,expected", [([], "move"), ([OTHER], "return")])
def test_known_eui_moves_or_returns_and_preserves_other_bytes(tmp_path, history, expected):
    path = _map(
        tmp_path,
        {"extaddr": ADDR, "Extended MAC": ADDR, "deviceLabel": "Keep me", "eui": EUI,
         "previousExtAddresses": history, "comment": "Keep this too"},
        {"extAddress": THIRD, "deviceLabel": "Untouched", "other": {"x": 1}},
    )
    original = path.read_bytes()
    _cli(tmp_path, (OTHER, EUI, NOW))
    preview = _run(tmp_path)
    assert _actions(preview)[OTHER][0] == expected
    assert path.read_bytes() == original and not path.with_name(path.name + ".lock").exists()
    assert _run(tmp_path, apply=True)["commitState"] == "committed"
    assert path.with_name(path.name + ".bak").read_bytes() == original
    assert _object_spans(original)[1] == _object_spans(path.read_bytes())[1]
    moved = _rows(tmp_path)[0]
    assert moved["extAddress"] == moved["extaddr"] == moved["Extended MAC"] == OTHER
    assert moved["previousExtAddresses"] == [ADDR]
    assert (moved["deviceLabel"], moved["comment"]) == ("Keep me", "Keep this too")
    assert "labelSource" not in moved


@pytest.mark.parametrize("old_time,new_time,expected", [
    (EARLIER, NOW, "move"), (NOW, NOW, "skipped"), (NOW, EARLIER, "skipped"),
])
@pytest.mark.parametrize("old_reports_eui", [True, False])
def test_newest_diagnostic_sighting_wins(tmp_path, old_time, new_time, expected, old_reports_eui):
    path = _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Owner", "eui": EUI})
    before = path.read_bytes()
    _cli(tmp_path, (ADDR, EUI if old_reports_eui else None, old_time), (OTHER, EUI, new_time))
    result = _run(tmp_path, apply=True)
    assert _actions(result)[OTHER][0] == expected
    assert (path.read_bytes() == before) == (expected == "skipped")


def test_address_reused_by_another_device_does_not_block_the_move(tmp_path):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Owner", "eui": EUI})
    _cli(tmp_path, (ADDR, EUI2, NOW), (OTHER, EUI, NOW))
    _run(tmp_path, apply=True)
    assert _rows(tmp_path)[0]["extAddress"] == OTHER
    _run(tmp_path, apply=True)
    owner, reused = _rows(tmp_path)
    assert (owner["deviceLabel"], owner["previousExtAddresses"]) == ("Owner", [])
    assert (reused["extAddress"], reused["eui"]) == (ADDR, EUI2)
    assert _run(tmp_path, apply=True)["commitState"] == "not-committed"


def test_name_only_source_cannot_block_a_move(tmp_path):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Owner", "eui": EUI})
    _cli(tmp_path, (OTHER, EUI, EARLIER))
    _write(tmp_path, THREAD_WATCH_DEVICES_FILENAME, [_watch(ADDR, "Owner")])
    _run(tmp_path, apply=True)
    assert _rows(tmp_path)[0]["extAddress"] == OTHER


def test_fill_and_release_of_reused_history(tmp_path):
    _map(
        tmp_path,
        {"extAddress": ADDR, "deviceLabel": "Old owner", "eui": EUI, "previousExtAddresses": [OTHER]},
        {"extAddress": THIRD, "deviceLabel": "Operator label"},
    )
    _cli(tmp_path, (OTHER, EUI2, NOW), (THIRD, "c" * 16, NOW))
    result = _run(tmp_path, apply=True)
    assert (result["counts"]["insert"], result["counts"]["fill"]) == (1, 1)
    old, filled, inserted = _rows(tmp_path)
    assert (old["extAddress"], old["previousExtAddresses"]) == (ADDR, [])
    assert (filled["deviceLabel"], filled["eui"]) == ("Operator label", "c" * 16)
    assert (inserted["extAddress"], inserted["eui"]) == (OTHER, EUI2)


@pytest.mark.parametrize("rows,sightings,reason", [
    ([{"extAddress": ADDR, "deviceLabel": "A", "eui": EUI2}], [(ADDR, EUI, NOW)], "address-has-different-eui"),
    ([{"extAddress": ADDR, "deviceLabel": "A", "previousExtAddresses": [OTHER]}], [(OTHER, EUI, NOW)],
     "previous-owner-not-distinct"),
    ([], [(ADDR, EUI, NOW), (ADDR, EUI2, NOW)], "inconsistent-address-eui-observations"),
])
def test_conflicts_leave_the_map_unchanged(tmp_path, rows, sightings, reason):
    path = _map(tmp_path, *rows)
    before = path.read_bytes(), path.stat().st_mtime_ns
    _cli(tmp_path, *sightings)
    result = _run(tmp_path, apply=True)
    assert [item[1] for item in _actions(result).values()] == [reason]
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert not list(tmp_path.glob("*.bak*"))


def test_identity_merge_conflict_is_not_overruled_by_another_source(tmp_path):
    _cli(tmp_path, (ADDR, EUI, NOW))
    _write(tmp_path, OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME, [
        {"extAddress": ADDR, "eui": EUI, "_merge_conflicts": [{"path": "eui"}]},
    ])
    result = _run(tmp_path, apply=True)
    assert result["counts"]["conflict"] == 1 and result["commitState"] == "not-committed"


def test_late_eui_folds_untouched_automatic_row_into_its_device(tmp_path):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Kitchen", "eui": EUI, "comment": "mine"})
    _cli(tmp_path, (OTHER, None, EARLIER))
    _run(tmp_path, apply=True)
    assert len(_rows(tmp_path)) == 2
    _cli(tmp_path, (OTHER, EUI, NOW))
    _run(tmp_path, apply=True)
    row, = _rows(tmp_path)
    assert (row["extAddress"], row["deviceLabel"], row["comment"]) == (OTHER, "Kitchen", "mine")
    assert row["previousExtAddresses"] == [ADDR]


@pytest.mark.parametrize("operator_fields", [{}, {"labelSource": "found", "comment": "Note"}])
def test_late_eui_never_removes_a_row_the_operator_touched(tmp_path, operator_fields):
    path = _map(
        tmp_path, {"extAddress": ADDR, "deviceLabel": "Kitchen", "eui": EUI},
        {"extAddress": OTHER, "deviceLabel": "Mine", **operator_fields},
    )
    before = path.read_bytes()
    _cli(tmp_path, (OTHER, EUI, NOW))
    assert _actions(_run(tmp_path, apply=True))[OTHER] == ("conflict", "address-has-different-owner")
    assert path.read_bytes() == before


# Evidence


def test_mtime_is_used_only_when_the_row_has_no_time(tmp_path):
    path = _write(tmp_path, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, [
        {"extAddress": ADDR},
        {"extAddress": OTHER, "capturedAtIso": "invalid"},
        {"extAddress": THIRD, "capturedAtIso": (NOW - timedelta(seconds=61)).isoformat()},
        {"extAddress": "4" * 16, "capturedAtIso": (NOW + timedelta(seconds=1)).isoformat()},
        {"extAddress": "5" * 16, "capturedAtIso": (NOW - timedelta(seconds=60)).isoformat()},
    ])
    result = _run(tmp_path, max_age=60)
    assert set(_actions(result)) == {ADDR, "5" * 16}
    source = _source(result, path.name)
    assert source["excluded"] == {"invalid-observation-time": 1, "stale-observation": 1, "future-observation": 1}
    assert set(source["freshness"]) == {"file-mtime", "observation-timestamp"}
    os.utime(path, (NOW.timestamp() - 61, NOW.timestamp() - 61))
    assert set(_actions(_run(tmp_path, max_age=60))) == {"5" * 16}


@pytest.mark.parametrize("name", [OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME])
def test_rest_rows_qualify_without_an_outcome_file(tmp_path, name):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Owner", "eui": EUI})
    _write(tmp_path, name, [{"extAddress": OTHER, "eui": EUI, "created": NOW.isoformat()}])
    _run(tmp_path, apply=True)
    assert _rows(tmp_path)[0]["extAddress"] == OTHER


@pytest.mark.parametrize("spoil,status", [
    (lambda path: path.write_text("{"), "malformed"),
    (lambda path: path.write_text('{"rows": []}'), "malformed"),
    (lambda path: _scope(path, digest="bad"), "invalid-companion"),
    (lambda path: _scope(path, pan="f" * 15 + "0"), "wrong-network"),
    (lambda path: path.unlink(), "missing"),
])
@pytest.mark.parametrize("name", SOURCE_FILES)
def test_one_unusable_source_does_not_block_the_others(tmp_path, name, spoil, status):
    good = OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME
    if name == good:
        good = OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME
    _write(tmp_path, good, [{"extAddress": ADDR, "eui": EUI}])
    spoil(_write(tmp_path, name, []))
    result = _run(tmp_path, apply=True)
    assert _source(result, name)["status"] == status
    assert _rows(tmp_path)[0]["eui"] == EUI


@pytest.mark.parametrize("content,error", [
    (b"{", ValueError), (b"{}", ValueError),
    (json.dumps([{"extAddress": ADDR, "deviceLabel": "A", "previousExtAddresses": [OTHER]},
                 {"extAddress": OTHER, "deviceLabel": "B"}]).encode(), OwnershipError),
])
def test_invalid_map_stops_maintenance_unchanged(tmp_path, content, error):
    path = tmp_path / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    path.write_bytes(content)
    _cli(tmp_path, (THIRD, EUI, NOW))
    with pytest.raises(error):
        _run(tmp_path, apply=True)
    assert path.read_bytes() == content


# Adding devices and naming them


def test_empty_map_fills_from_every_source_and_repeat_writes_nothing(tmp_path):
    addresses = [f"{index:016x}" for index in range(1, 9)]
    router, matter, eve, hap, watch, model, bare, tools = addresses
    ips = {eve: "fd00::a", hap: "fd00::b"}
    _cli(tmp_path, *[(address, None, NOW, *([ips[address]] if address in ips else ()))
                     for address in (eve, hap, watch, model, bare)])
    _write(tmp_path, MDNS_SCOPES_BR_FILENAME, [_router(router, "Office BR")])
    _write(tmp_path, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, [
        _matter(matter, label="Hall Light"), _matter(model, vendor="Acme", model="Acme Plug"),
    ])
    _write(tmp_path, EVE_NATIVE_LAYOUT_FILENAME, {"nodes": [{"name": "Eve Door", "ip_addresses": ["FD00::A"]}]})
    _write(tmp_path, MDNS_SCOPES_HAP_FILENAME, [
        {"scope": "_hap._udp.local.", "event": "add", "name": "Lock._hap._udp.local.", "omrIpv6Address": "fd00::b"},
    ])
    _write(tmp_path, THREAD_WATCH_DEVICES_FILENAME, [_watch(watch, "Watched")])
    _write(tmp_path, THREAD_TOOLS_DIAGNOSTICS_FILENAME, {"diagnostics": [{"extMacAddr": tools, "eui64": EUI}]})
    assert _run(tmp_path, apply=True)["counts"]["insert"] == 8
    assert {row["extAddress"]: (row["deviceLabel"], row["labelSource"]) for row in _rows(tmp_path)} == {
        router: ("Office BR", "mdns-br"), matter: ("Hall Light", "ha-matter"), eve: ("Eve Door", "eve"),
        hap: ("Lock", "mdns-hap"), watch: ("Watched", "thread-watch"), model: ("Acme Plug", "generated"),
        bare: (f"found-{bare}", "found"), tools: (f"found-{tools}", "found"),
    }
    path = tmp_path / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    before = path.read_bytes(), path.stat().st_mtime_ns
    assert _run(tmp_path, apply=True)["commitState"] == "not-committed"
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_name_order_skips_placeholders_ambiguity_and_disagreement(tmp_path):
    _cli(tmp_path, (ADDR, None, NOW, IP), (OTHER, None, NOW, IP2, "fd00::9"), (THIRD, None, NOW, "fd00::9"))
    _write(tmp_path, EVE_NATIVE_LAYOUT_FILENAME, {"nodes": [
        {"name": "Router A8", "ip_addresses": [IP]},
        {"name": "Shared", "ip_addresses": ["fd00::9"]},
        {"name": "Locator only", "ip_addresses": ["fd00::ff:fe00:1800", "fe80::1"]},
        {"name": "One", "ip_addresses": [IP2]}, {"name": "Two", "ip_addresses": [IP2]},
    ]})
    _write(tmp_path, THREAD_WATCH_DEVICES_FILENAME, [
        _watch(ADDR, "Usable"), _watch(OTHER, "found-1800"), _watch(THIRD, None),
    ])
    _run(tmp_path, apply=True)
    assert [row["deviceLabel"] for row in _rows(tmp_path)] == ["Usable", f"found-{OTHER}", f"found-{THIRD}"]


def test_repeated_names_get_a_stable_suffix_within_the_length_limit(tmp_path):
    long = "x" * 128
    _map(tmp_path, {"extAddress": THIRD, "deviceLabel": "mine"})
    _write(tmp_path, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, [
        _matter(ADDR, label=long), _matter(OTHER, label=long), _matter("4" * 16, label="Mine"),
    ])
    _cli(tmp_path, *[(address, None, NOW) for address in (ADDR, OTHER, "4" * 16)])
    _run(tmp_path, apply=True)
    assert [row["deviceLabel"] for row in _rows(tmp_path)] == [
        "mine", "x" * 122 + " #1111", "x" * 122 + " #2222", "Mine #4444"]
    assert _run(tmp_path, apply=True)["commitState"] == "not-committed"


@pytest.mark.parametrize("source,rows", [
    (THREAD_WATCH_DEVICES_FILENAME, [
        _watch(ADDR, "Kitchen"), _watch(OTHER, None), _watch(THIRD, "Rotated", rotated_to="9" * 16),
        _watch("4" * 16, "Gone", last_seen=NOW.timestamp() - 90000), _watch("5" * 16, "New")]),
    (MDNS_SCOPES_BR_FILENAME, [
        _router(ADDR, "Kitchen"), _router(OTHER, "Other net", extPanId="9" * 16), _router(THIRD, "Left", event="remove"),
        _router("4" * 16, "Gone", capturedAtIso="2026-11-01T00:00:00Z"), _router("5" * 16, "New")]),
    (HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, [
        _matter(ADDR, label="Kitchen"), _matter(OTHER, label="Offline", available=False),
        _matter("5" * 16, label="New")]),
])
def test_presence_sources_add_only_recent_new_named_devices(tmp_path, source, rows):
    _map(tmp_path, {"extAddress": "8" * 16, "deviceLabel": "Kitchen", "eui": EUI})
    _write(tmp_path, source, rows)
    _run(tmp_path, apply=True)
    assert [row["deviceLabel"] for row in _rows(tmp_path)] == ["Kitchen", "New"]


def test_presence_sources_wait_when_addresses_share_a_name(tmp_path):
    _map(tmp_path, {"extAddress": THIRD, "deviceLabel": f"found-{THIRD}"})
    _write(tmp_path, MDNS_SCOPES_BR_FILENAME, [_router(OTHER, "Kitchen"), _router("5" * 16, "Office")])
    _write(tmp_path, THREAD_WATCH_DEVICES_FILENAME, [_watch(ADDR, "Kitchen"), _watch(THIRD, "Office")])
    result = _run(tmp_path, apply=True)
    assert [row["deviceLabel"] for row in _rows(tmp_path)] == ["Office"]
    assert result["counts"]["skipped"] == 3


def test_names_have_no_age_limit(tmp_path):
    _cli(tmp_path, (ADDR, None, NOW, IP))
    path = _write(tmp_path, EVE_NATIVE_LAYOUT_FILENAME, {"nodes": [{"name": "Old export", "ip_addresses": [IP]}]})
    os.utime(path, (0, 0))
    _run(tmp_path, apply=True)
    assert _rows(tmp_path)[0]["deviceLabel"] == "Old export"


# Who owns a name


def test_operator_names_are_kept_and_hinted(tmp_path):
    path = _map(
        tmp_path, {"extAddress": ADDR, "deviceLabel": "My name"},
        {"extAddress": OTHER, "deviceLabel": "found-2222 near the door?"},
        {"extAddress": THIRD, "deviceLabel": "Odd", "labelSource": "not-a-source"},
    )
    before = path.read_bytes()
    _write(tmp_path, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME,
           [_matter(address, label="Source name") for address in (ADDR, OTHER, THIRD)])
    result = _run(tmp_path, apply=True)
    assert path.read_bytes() == before
    assert [(hint["extAddress"], hint["suggestedLabel"]) for hint in result["hints"]] == [(OTHER, "Source name")]


def test_automatic_name_improves_refreshes_and_never_downgrades(tmp_path):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": f"found-{ADDR}"})
    _write(tmp_path, THREAD_WATCH_DEVICES_FILENAME, [_watch(ADDR, "Watched")])

    def label_after(ha_rows):
        ha = _write(tmp_path, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, ha_rows)
        _run(tmp_path, apply=True)
        ha.unlink()
        row, = _rows(tmp_path)
        return row["deviceLabel"], row["labelSource"]

    assert label_after([]) == ("Watched", "thread-watch")
    assert label_after([_matter(ADDR, label="First")]) == ("First", "ha-matter")
    assert label_after([_matter(ADDR, label="Second")]) == ("Second", "ha-matter")
    assert label_after([]) == ("Second", "ha-matter")


@pytest.mark.parametrize("edit", [
    lambda path: upsert_device_label(path, ADDR, "Edited"),
    lambda path: save_label(path.parent, ADDR, {"deviceLabel": "Edited"}),
])
def test_operator_edit_stops_automatic_refresh(tmp_path, edit):
    path = _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Auto", "labelSource": "thread-watch"})
    edit(path)
    assert "labelSource" not in _rows(tmp_path)[0]
    _write(tmp_path, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, [_matter(ADDR, label="Source name")])
    _run(tmp_path, apply=True)
    assert _rows(tmp_path)[0]["deviceLabel"] == "Edited"


def test_eui_and_comment_edits_keep_automatic_ownership(tmp_path):
    path = _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Auto", "labelSource": "eve"})
    upsert_device_label(path, ADDR, "Auto", comment="Note")
    save_label(tmp_path, ADDR, {"deviceLabel": "Auto", "observedEui": EUI})
    row, = _rows(tmp_path)
    assert (row["labelSource"], row["comment"], row["eui"]) == ("eve", "Note", EUI)


def test_move_and_relabel_in_one_run(tmp_path):
    _map(tmp_path, {"extAddress": ADDR, "deviceLabel": f"found-{ADDR}", "eui": EUI})
    _cli(tmp_path, (OTHER, EUI, NOW))
    _write(tmp_path, MDNS_SCOPES_BR_FILENAME, [_router(OTHER, "Office BR")])
    result = _run(tmp_path, apply=True)
    assert (result["counts"]["move"], result["counts"]["relabel"], result["appliedCount"]) == (1, 1, 2)
    assert len({item["id"] for item in result["decisions"]}) == 2
    assert _rows(tmp_path)[0]["deviceLabel"] == "Office BR"


# Writing safely


def test_apply_waits_for_the_map_lock_but_preview_does_not(tmp_path, monkeypatch):
    import td_device_label_maintenance as maintenance

    path = _map(tmp_path)
    _cli(tmp_path, (ADDR, EUI, NOW))
    monkeypatch.setattr(maintenance, "MAP_LOCK_TIMEOUT", 0)
    with _map_lock(path):
        assert _run(tmp_path)["counts"]["insert"] == 1
        with pytest.raises(MapBusyError):
            _run(tmp_path, apply=True)
    assert _rows(tmp_path) == []


def test_map_changed_during_apply_is_not_overwritten(tmp_path, monkeypatch):
    import td_device_label_maintenance as maintenance

    path = _map(tmp_path)
    _cli(tmp_path, (ADDR, EUI, NOW))
    evaluate = maintenance._evaluate

    def racing(*args):
        result = evaluate(*args)
        _map(tmp_path, {"extAddress": OTHER, "deviceLabel": "Hand edit"})
        return result

    monkeypatch.setattr(maintenance, "_evaluate", racing)
    with pytest.raises(ValueError, match="changed during maintenance"):
        _run(tmp_path, apply=True)
    assert json.loads(path.read_bytes())[0]["deviceLabel"] == "Hand edit"


def test_daily_backup_keeps_first_version_of_day_and_newest_five(tmp_path):
    path = _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Original"})
    original = path.read_bytes()
    for day in range(1, 7):
        path.with_name(f"{path.name}.bak-2020-01-0{day}").write_text("old")
    hand_made = path.with_name(f"{path.name}.bak-2020-01-01-mine")
    hand_made.write_text("keep")
    upsert_device_label(path, ADDR, "Second")
    second = path.read_bytes()
    upsert_device_label(path, ADDR, "Third")
    dated = sorted(tmp_path.glob("*.bak-????-??-??"))
    assert [item.name[-10:] for item in dated[:-1]] == [f"2020-01-0{day}" for day in range(3, 7)]
    assert dated[-1].read_bytes() == original
    assert path.with_name(path.name + ".bak").read_bytes() == second
    assert hand_made.exists()


# Command line


def _main(*args):
    from td_cli import main
    return main([str(arg) for arg in args])


@pytest.fixture
def no_network_env(monkeypatch):
    monkeypatch.delenv("TD_EXT_PAN_ID", raising=False)


def test_network_defaults_to_environment_then_cached_info(tmp_path, monkeypatch, capsys, no_network_env):
    argv = ("--datadir", tmp_path, "device-label", "--maintain", "--json")
    assert _main(*argv) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out)["status"] == "error" and "TD_EXT_PAN_ID" in captured.err
    _write(tmp_path, OTBR_CLI_THREAD_NETWORK_INFO_FILENAME, {"extPanId": PAN})
    assert _main(*argv) == 0
    assert json.loads(capsys.readouterr().out)["network"] == NETWORK
    monkeypatch.setenv("TD_EXT_PAN_ID", "9" * 16)
    assert _main(*argv) == 0
    assert json.loads(capsys.readouterr().out)["network"] == "extpan:" + "9" * 16


def test_preview_table_then_apply(tmp_path, capsys):
    _write(tmp_path, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, [
        {"extAddress": OTHER, "eui": EUI, "capturedAtIso": datetime.now(timezone.utc).isoformat()}])
    path = _map(tmp_path, {"extAddress": ADDR, "deviceLabel": "Kitchen", "eui": EUI})
    before = path.read_bytes()
    argv = ("--datadir", tmp_path, "device-label", "--maintain", "--network", NETWORK)
    assert _main(*argv) == 0
    output = capsys.readouterr().out
    assert f"{ADDR} -> {OTHER}  Kitchen" in output and "Add --apply" in output
    assert path.read_bytes() == before
    assert _main(*argv, "--apply") == 0
    assert "Label map saved." in capsys.readouterr().out
    assert _rows(tmp_path)[0]["extAddress"] == OTHER


def test_bare_command_prints_help_and_writes_nothing(tmp_path, capsys):
    _write(tmp_path, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, [{"extAddress": ADDR, "deviceLabel": "X"}])
    assert _main("--datadir", tmp_path, "device-label") == 0
    assert "--maintain" in capsys.readouterr().out
    assert not (tmp_path / EXTADDR_DEVICE_LABEL_MAP_FILENAME).exists()


@pytest.mark.parametrize("options", [
    ("--apply",), ("--maintain", "--summary"), ("--maintain", "--comment", ""), ("--maintain", "--dry-run"),
    ("--update-extaddr", ADDR), ("--update-extaddr", ADDR, "--device-label", "X", "--apply"),
    ("--read-extaddr", ADDR, "--network", NETWORK), ("--maintain", "--merge-input-file", "x.json"),
    ("--sync-eui",), ("--merge-mdns-br",), ("--maintain", "--auto-apply"),
])
def test_invalid_or_removed_options_are_rejected(tmp_path, options):
    with pytest.raises(SystemExit) as exc:
        _main("--datadir", tmp_path, "device-label", *options)
    assert exc.value.code == 2
