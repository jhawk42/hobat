from __future__ import annotations

import argparse
from unittest.mock import patch

import pytest

import td_cli


def _dispatch(argv: list[str]) -> int:
    parser = td_cli.build_parser()
    args, extras = parser.parse_known_args(argv)
    return td_cli.dispatch(args, extras, parser)


@pytest.mark.parametrize(
    ("argv", "usage"),
    [
        (["system"], "usage: td_cli system"),
        (["system", "backups"], "usage: td_cli system backups"),
        (["system", "database"], "usage: td_cli system database"),
        (["system", "device"], "usage: td_cli system device"),
        (["system", "scheduler"], "usage: td_cli system scheduler"),
    ],
)
def test_command_without_subcommand_prints_help(argv, usage, capsys):
    assert td_cli.main(argv) == 0

    assert usage in capsys.readouterr().out


@pytest.mark.parametrize(("argv", "forwarded"), [
    (["health"], []),
    (["health", "--night", "2026-12-21", "--json"], ["--json", "--night", "2026-12-21"]),
    (["health", "--changes", "--network", "extpan:1"], ["--changes", "--network", "extpan:1"]),
    (["health", "migrate", "--check", "--json"], ["migrate", "--check", "--json"]),
    (["health", "roster", "--network", "extpan:1"], ["roster", "--network", "extpan:1"]),
    (["health", "process", "--json"], ["process", "--json"]),
    (["health", "purge", "--all", "--dry-run"], ["purge", "--all", "--dry-run"]),
])
def test_health_options_and_commands_reach_the_health_cli(argv, forwarded):
    with patch.object(td_cli.td_health_cli, "main", return_value=0) as health_main:
        assert _dispatch(["--datadir", "/tmp/td", *argv]) == 0
    health_main.assert_called_once_with(["--datadir", "/tmp/td", *forwarded])


def test_system_database_repack_is_forwarded_to_system_cli():
    with patch.object(td_cli.td_system_cli, "main", return_value=7) as system_main:
        rc = _dispatch([
            "--datadir", "/tmp/td", "system", "database", "repack",
        ])

    system_main.assert_called_once_with([
        "--datadir", "/tmp/td", "database", "repack",
    ])
    assert rc == 7


@pytest.mark.parametrize("action", ["status", "list", "run-now", "pause", "resume", "cancel"])
def test_system_scheduler_dispatch(action):
    extras = ["job1"] if action == "cancel" else []
    extras += ["--server-url", "http://hobat.test", "--json"]
    if action == "run-now":
        extras += ["--apply", "--quick"]
    with patch.object(td_cli.td_system_cli, "main", return_value=7) as system_main:
        assert _dispatch(["system", "scheduler", action, *extras]) == 7
    system_main.assert_called_once_with(["scheduler", action, *extras])


def test_mdns_without_scope_prints_help_without_browsing(capsys):
    with patch.object(td_cli.mdns_thread_scopes, "main") as mdns_main:
        assert td_cli.main(["mdns"]) == 0

    mdns_main.assert_not_called()
    assert "usage: td_cli mdns" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "module_name", "expected_argv"),
    [
        (
            ["--datadir", "/tmp/td", "process-eve", "--input", "eve.json"],
            "eve_process",
            ["--datadir", "/tmp/td", "--input", "eve.json"],
        ),
        (
            ["merge-dataset", "--input", "source.json"],
            "merge_dataset",
            ["--input", "source.json"],
        ),
        (
            ["device-label", "--input", "topology.json"],
            "device_label",
            ["--input", "topology.json"],
        ),
        (
            ["otbr-restapi", "download", "--url", "http://otbr.test"],
            "otbr_restapi_download",
            ["--url", "http://otbr.test"],
        ),
    ],
)
def test_family_forwarding_matrix(argv, module_name, expected_argv):
    module = getattr(td_cli, module_name)
    with patch.object(module, "main", return_value=7) as module_main:
        rc = _dispatch(argv)

    module_main.assert_called_once_with(expected_argv)
    assert rc == 7


def test_removed_merge_data_alias_is_rejected(capsys):
    with pytest.raises(SystemExit) as exc_info:
        _dispatch(["merge-data", "--input", "source.json"])

    assert exc_info.value.code == 2
    assert "invalid choice: 'merge-data'" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("argv", "module_name", "expected_argv"),
    [
        (["otbr-cli", "thread-network-info"], "otbr_cli_thread_network_info", []),
        (["otbr-cli", "router-table"], "otbr_cli_router_table", []),
        (["otbr-cli", "meshdiag", "topology"], "otbr_cli_meshdiag_topology", []),
        (
            ["otbr-cli", "meshdiag", "routerneighbortable"],
            "otbr_cli_meshdiag_routerneighbortable",
            [],
        ),
        (["otbr-cli", "meshdiag", "childtable"], "otbr_cli_meshdiag_childtable", []),
        (["otbr-cli", "meshdiag", "childip6"], "otbr_cli_meshdiag_childip6", []),
        (
            ["otbr-cli", "networkdiag", "multicast-network"],
            "otbr_cli_networkdiag_topology",
            ["multicast-network"],
        ),
        (
            ["otbr-cli", "networkdiag", "multicast-neighbors"],
            "otbr_cli_networkdiag_topology",
            ["multicast-neighbors"],
        ),
        (
            ["otbr-cli", "networkdiag", "multicast-nodes", "--datadir", "/tmp/td"],
            "otbr_cli_networkdiag_topology",
            ["--datadir", "/tmp/td", "multicast-nodes"],
        ),
        (
            ["otbr-cli", "networkdiag", "fetch-all"],
            "otbr_cli_networkdiag_topology",
            ["fetch-all", "--children-fetch-fast", "--children-fetch-detail-no", "--multicast-nodes"],
        ),
        (
            ["otbr-cli", "networkdiag", "fetch-all", "--multicast-nodes"],
            "otbr_cli_networkdiag_topology",
            ["fetch-all", "--children-fetch-fast", "--children-fetch-detail-no", "--multicast-nodes"],
        ),
        (
            ["otbr-cli", "networkdiag", "fetch-all", "--no-multicast-nodes"],
            "otbr_cli_networkdiag_topology",
            ["fetch-all", "--children-fetch-fast", "--children-fetch-detail-no", "--no-multicast-nodes"],
        ),
    ],
)
def test_otbr_cli_leaf_dispatch_matrix(argv, module_name, expected_argv):
    module = getattr(td_cli, module_name)
    with patch.object(module, "main", return_value=0) as module_main:
        assert _dispatch(argv) == 0

    module_main.assert_called_once_with(expected_argv)


@pytest.mark.parametrize(
    "resource",
    ["node", "devices", "diagnostics", "actions", "mesh-diagnostics", "topology"],
)
def test_restapi_resource_dispatch_matrix(resource):
    with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as module_main:
        assert _dispatch(["otbr-restapi", resource, "list"]) == 0

    module_main.assert_called_once_with([resource, "list"])


def test_restapi_global_options_preserve_exact_forwarding_order():
    argv = [
        "--datadir", "/tmp/td", "otbr-restapi",
        "--output", "result.json", "--host", "otbr.test", "--port", "9090",
        "--base-url", "http://otbr.test", "--timeout", "12",
        "--accept", "application/json", "--raw", "--poll-interval", "0.5",
        "--poll-timeout", "40", "--no-progress", "--no-auto-output",
        "--debug", "--lab", "devices", "list",
    ]
    with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as module_main:
        assert _dispatch(argv) == 0

    module_main.assert_called_once_with(
        [
            "--datadir", "/tmp/td", "--output", "result.json",
            "--host", "otbr.test", "--port", "9090",
            "--base-url", "http://otbr.test", "--timeout", "12",
            "--accept", "application/json", "--raw", "--poll-interval", "0.5",
            "--poll-timeout", "40.0", "--no-progress", "--no-auto-output",
            "--debug", "--lab", "devices", "list",
        ]
    )


def test_thread_watch_dispatch_forwards_owner_options():
    argv = [
        "--datadir",
        "/tmp/td",
        "thread-watch",
        "--host",
        "watch.local",
        "--port",
        "9191",
        "--connect-timeout",
        "4",
        "--request-timeout",
        "8",
        "--output",
        "custom.json",
        "--no-stdout-json",
        "devices",
        "fetch-all",
    ]
    with patch.object(td_cli.thread_watch_cli, "main", return_value=7) as owner:
        assert _dispatch(argv) == 7

    owner.assert_called_once_with(
        [
            "--datadir",
            "/tmp/td",
            "--host",
            "watch.local",
            "--port",
            "9191",
            "--connect-timeout",
            "4.0",
            "--request-timeout",
            "8.0",
            "--output",
            "custom.json",
            "--no-stdout-json",
            "devices",
            "fetch-all",
        ]
    )


@pytest.mark.parametrize(("raw_rc", "expected_rc"), [(None, 0), (5, 5), ("bad", 1)])
def test_family_return_codes_use_shared_normalization(raw_rc, expected_rc):
    with patch.object(td_cli.eve_process, "main", return_value=raw_rc):
        assert _dispatch(["process-eve"]) == expected_rc


@pytest.mark.parametrize(
    "argv",
    [
        ["otbr-restapi", "node", "state", "get"],
        ["otbr-restapi", "node", "dataset", "active", "get"],
        ["otbr-restapi", "actions", "enqueue", "get-network-diagnostic"],
        ["otbr-restapi", "actions", "list", "add-thread-device"],
    ],
)
def test_non_experimental_rest_commands_are_not_lab_gated(argv):
    with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as module_main:
        assert _dispatch(argv) == 0

    module_main.assert_called_once()


def test_experimental_rest_command_metadata_is_exact():
    assert td_cli._EXPERIMENTAL_RESTAPI_COMMANDS == {
        ("node", "state", "set"),
        ("node", "dataset", "active", "set"),
        ("actions", "enqueue", "add-thread-device"),
        ("actions", "enqueue", "reset-network-diag-counter"),
    }


def test_dispatch_rejects_unknown_family():
    parser = td_cli.build_parser()
    args = argparse.Namespace(command="unknown", datadir=None)

    with pytest.raises(ValueError, match="Unhandled command: unknown"):
        td_cli.dispatch(args, [], parser)