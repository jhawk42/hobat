"""Commands of td_cli health."""

from __future__ import annotations

import io
import json
from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

import td_cli
import td_health_cli
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_schema import SCHEMA_VERSION
from td_health_sqlite import SQLiteHealthStore
from test_td_health_migrations import _create_schema_fixture
from test_td_health_sqlite import _database_dump, _result, expect_device


def _run_cli(*arguments) -> tuple[int, str, str]:
    output, errors = io.StringIO(), io.StringIO()
    with redirect_stdout(output), redirect_stderr(errors):
        code = td_cli.main(list(arguments))
    return code, output.getvalue(), errors.getvalue()


def test_schema_migration_check_is_read_only_and_apply_is_verified(tmp_path) -> None:
    database_path = tmp_path / HOBAT_DATABASE_FILENAME
    _create_schema_fixture(database_path, 3)
    before_database = database_path.read_bytes()
    before_entries = sorted(path.name for path in tmp_path.iterdir())

    output = io.StringIO()
    with redirect_stdout(output):
        assert td_health_cli.main(
            ["--datadir", str(tmp_path), "migrate", "--check", "--json"]
        ) == 0
    check = json.loads(output.getvalue())
    assert check["operation"] == "check"
    assert check["outcome"] == "pending"
    assert check["sourceSchemaVersion"] == 3
    assert check["targetSchemaVersion"] == SCHEMA_VERSION
    assert [item["toVersion"] for item in check["migrations"]] == list(range(4, SCHEMA_VERSION + 1))
    assert check["backupRequired"] and not check["backupVerified"]
    assert database_path.read_bytes() == before_database
    assert sorted(path.name for path in tmp_path.iterdir()) == before_entries

    output = io.StringIO()
    with redirect_stdout(output):
        assert td_health_cli.main(
            ["--datadir", str(tmp_path), "migrate", "--apply", "--json"]
        ) == 0
    applied = json.loads(output.getvalue())
    assert applied["operation"] == "apply"
    assert applied["outcome"] == "applied"
    assert applied["backupVerified"]
    backup_path = Path(applied["backupPath"])
    assert backup_path.is_file()
    metadata = json.loads(backup_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert metadata["sourceSchemaVersion"] == 3
    assert metadata["targetSchemaVersion"] == SCHEMA_VERSION
    assert metadata["integrityCheck"] == "ok"

    output = io.StringIO()
    with redirect_stdout(output):
        assert td_health_cli.main(
            ["--datadir", str(tmp_path), "migrate", "--apply", "--json"]
        ) == 0
    again = json.loads(output.getvalue())
    assert (again["outcome"], again["recoveryCopiesDeleted"]) == ("current", 0)


def test_schema_migration_check_does_not_create_missing_data_directory(tmp_path) -> None:
    missing = tmp_path / "not-created"
    output = io.StringIO()
    with redirect_stdout(output):
        assert td_health_cli.main(
            ["--datadir", str(missing), "migrate", "--check", "--json"]
        ) == 0
    report = json.loads(output.getvalue())
    assert report["outcome"] == "no-store"
    assert not missing.exists()


def test_removed_commands_are_rejected() -> None:
    for command in ("process-dataset", "compare", "prepare-history", "migrate-history",
                    "purge-retired-results", "purge-all", "purge-by-device"):
        with pytest.raises(SystemExit), redirect_stderr(io.StringIO()):
            td_health_cli.build_parser().parse_args([command])


def test_purge_preview_does_not_upgrade_the_database(tmp_path) -> None:
    path = tmp_path / HOBAT_DATABASE_FILENAME
    _create_schema_fixture(path, 12)
    before = path.read_bytes()
    code, _, errors = _run_cli("--datadir", str(tmp_path), "health", "purge", "--dry-run")
    assert code == 1 and "must be upgraded first" in errors
    assert path.read_bytes() == before


@pytest.fixture
def aged_store(tmp_path):
    """Four nights. With the clock on September 12 and 10 days kept, night 2 is at the cutoff."""
    store = SQLiteHealthStore(tmp_path / HOBAT_DATABASE_FILENAME)
    expect_device(store, "extpan:78b9775b001c1cbe", "extaddr:8672766ae0578187", "Router", "expected")
    for number, day in enumerate((1, 2, 4, 12), start=1):
        store.save_check(*_result(str(number), day=day))
    with patch.object(td_health_cli, "datetime") as clock:
        clock.now.return_value = datetime(2026, 9, 12, 0, 0, 2, tzinfo=timezone.utc)
        yield store


def test_age_purge_previews_confirms_and_repacks(aged_store) -> None:
    base = ("--datadir", str(aged_store.path.parent), "health", "purge")
    before = _database_dump(aged_store)
    preview = json.loads(_run_cli(*base, "--dry-run", "--json")[1])
    assert preview["command"] == "purge" and preview["cutoff"] == "2026-09-02T00:00:02+00:00"
    assert preview["deleted"]["observations"] == 1 and preview["deleted"]["expected_devices"] == 0
    with patch("builtins.input", return_value="n"):
        assert "Purge cancelled." in _run_cli(*base)[1]
    assert _database_dump(aged_store) == before
    with patch("builtins.input", return_value="y"):
        output = _run_cli(*base)[1]
    assert "- observations: 1" in output.splitlines()
    assert json.loads(_run_cli(*base, "--apply", "--json")[1])["deleted"]["observations"] == 0
    assert td_cli.main(["--datadir", base[1], "system", "database", "repack"]) == 0
    with closing(aged_store._connect()) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert connection.execute("SELECT COUNT(*) FROM observations").fetchone()[0] == 3


def test_purge_deletes_one_device_or_everything(aged_store) -> None:
    base = ("--datadir", str(aged_store.path.parent), "health", "purge", "--yes", "--json")
    device = json.loads(_run_cli(*base, "--device", "8672766ae0578187")[1])["deleted"]
    assert (device["device_samples"], device["expected_devices"], device["observations"]) == (4, 1, 0)
    assert json.loads(_run_cli(*base, "--all")[1])["deleted"]["observations"] == 4


@pytest.mark.parametrize("arguments", [
    ["--keep-days", "-1"], ["--keep-days", "3", "--all"], ["--all", "--device", "8672766ae0578187"],
    ["--network", "extpan:78b9775b001c1cbe"],
])
def test_purge_rejects_unusable_options(aged_store, arguments) -> None:
    before = _database_dump(aged_store)
    with pytest.raises(SystemExit) as error, redirect_stderr(io.StringIO()):
        td_health_cli.main(["--datadir", str(aged_store.path.parent), "purge", "--yes", *arguments])
    assert error.value.code == 2
    assert _database_dump(aged_store) == before


def test_health_without_a_database_reports_no_data_and_creates_nothing(tmp_path) -> None:
    missing = tmp_path / "missing"
    code, output, _ = _run_cli("--datadir", str(missing), "health")
    assert code == 0 and "No health data yet." in output
    assert not missing.exists()


def test_health_shows_the_result_changes_and_an_earlier_night(tmp_path, monkeypatch) -> None:
    from test_td_health_result import NETWORK, Network, device

    monkeypatch.setenv("TD_EXT_PAN_ID", NETWORK.removeprefix("extpan:"))
    monkeypatch.setenv("TZ", "UTC")
    network = Network(tmp_path / HOBAT_DATABASE_FILENAME)
    network.expect(*range(10))
    network.night(0.5, range(10))
    for day in (1.5, 2.5):
        network.night(day, range(9), links=[(0, 1, 0.12, -70)])
    base = ("--datadir", str(tmp_path), "health")
    store = SQLiteHealthStore(network.path, read_only=True)
    before = _database_dump(store)

    code, output, _ = _run_cli(*base)
    assert code == 0 and "Not checked: the newest OTBR data is" in output

    code, output, _ = _run_cli(*base, "--night", "2026-01-03")
    assert code == 0
    assert "Needs attention: 1 device offline, 1 new since last night" in output
    assert "- Offline: …0000000a (new)" in output
    assert "Lost 12% of messages. Check the receiving device." in output

    code, output, _ = _run_cli(*base, "--night", "2026-01-02", "--json")
    document = json.loads(output)
    assert (code, document["rating"]) == (0, "good")
    assert [item["deviceId"] for item in document["notSeen"]] == [device(9)]

    code, output, _ = _run_cli(*base, "--changes", "--night", "2026-01-02")
    assert code == 0 and "Disappeared:\n- …0000000a" in output

    code, _, errors = _run_cli(*base, "--night", "2026-01-09")
    assert code == 1 and "stored nights: 2026-01-01, 2026-01-02, 2026-01-03" in errors
    assert _database_dump(store) == before


@pytest.mark.parametrize(("arguments", "message"), [
    (["--night", "yesterday"], "--night must be a date"),
    (["--network", "home"], "canonical extpan"),
    (["--changes", "purge", "--dry-run"], "put options after 'purge'"),
])
def test_health_rejects_unusable_options(tmp_path, arguments, message) -> None:
    errors = io.StringIO()
    with redirect_stderr(errors), pytest.raises(SystemExit) as stopped:
        td_health_cli.main(["--datadir", str(tmp_path), *arguments])
    assert stopped.value.code == 2 and message in errors.getvalue()
    assert not (tmp_path / HOBAT_DATABASE_FILENAME).exists()


def test_top_level_migrate_upgrades_a_version_eleven_database(tmp_path) -> None:
    _create_schema_fixture(tmp_path / HOBAT_DATABASE_FILENAME, 11)
    code, output, errors = _run_cli(
        "--datadir", str(tmp_path), "health", "--network", "extpan:78b9775b001c1cbe",
    )
    assert code == 1 and "health migrate --apply" in errors
    code, output, _ = _run_cli("--datadir", str(tmp_path), "health", "migrate", "--check", "--json")
    assert code == 0 and json.loads(output)["migrations"][0]["toVersion"] == 12
    code, output, _ = _run_cli("--datadir", str(tmp_path), "health", "migrate", "--apply", "--json")
    assert code == 0 and json.loads(output)["outcome"] == "applied"
    code, output, _ = _run_cli(
        "--datadir", str(tmp_path), "health", "--network", "extpan:78b9775b001c1cbe",
    )
    assert code == 0 and "Not checked: no OTBR data in this check" in output


def test_health_process_rebuilds_changed_files_and_stores_each_check_once(tmp_path) -> None:
    from test_td_unified_dataset import NETWORK, _seed as seed_files

    base = ("--datadir", str(tmp_path), "health")
    code, _, errors = _run_cli(*base, "process")
    assert code == 1 and "health process:" in errors
    assert not list(tmp_path.glob("*.json"))

    seed_files(tmp_path, "otbr_restapi_unified")
    code, output, _ = _run_cli(*base, "process", "--json")
    first = json.loads(output)
    assert code == 0 and first["created"] is True and first["networkId"] == NETWORK
    assert first["sources"] == {
        "otbr-cli": "missing", "otbr-restapi": "complete", "ha-matter-ws": "missing",
    }
    assert json.loads(_run_cli(*base, "process", "--json")[1]) == {**first, "created": False}
    # Without OTBR CLI there is no cached network info; the stored check names the network.
    code, output, _ = _run_cli(*base, "--json")
    assert code == 0 and json.loads(output)["check"]["checkId"] == first["checkId"]

    seed_files(tmp_path, "otbr_cli_unified")
    second = json.loads(_run_cli(*base, "process", "--json")[1])
    assert second["created"] is True and second["sources"]["otbr-cli"] == "complete"


def test_health_process_keeps_to_its_own_network_when_mdns_sees_another(tmp_path) -> None:
    from test_td_unified_dataset import NETWORK, _save as save_file, _seed as seed_files

    seed_files(tmp_path, "otbr_cli_unified")
    seed_files(tmp_path, "mdns_unified")
    router = json.loads((tmp_path / "td-mdns-scopes-br.json").read_text())[0]
    save_file(tmp_path, "td-mdns-scopes-br.json", [
        {**router, "extAddress": "0011223344556677", "extPanId": NETWORK.removeprefix("extpan:")},
        {**router, "name": "neighbor", "extAddress": "fedcba9876543210", "extPanId": "1111111111111111"},
    ], scope=None)
    # The collector cannot name one network for this file.
    (tmp_path / "td-mdns-scopes-br.network.json").unlink()

    code, output, errors = _run_cli("--datadir", str(tmp_path), "health", "process", "--json")
    assert code == 0, errors
    assert json.loads(output)["networkId"] == NETWORK
    combined = json.loads((tmp_path / "td-merged-unified.network.json").read_text())
    assert combined["extPanId"] == NETWORK.removeprefix("extpan:")
