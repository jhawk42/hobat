"""Tests for td_cli.py build_parser(), dispatch(), and main()."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import call, patch

import td_cli
import td_webserver
import otbr_cli_networkdiag_topology


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _parse(argv: list[str]):
    """Strict parse. Raises SystemExit on invalid input."""
    return td_cli.build_parser().parse_args(argv)


def _parse_known(argv: list[str]):
    """Lenient parse for command forwarding tests."""
    return td_cli.build_parser().parse_known_args(argv)


def _structured_events(messages: list[str], event_name: str | None = None):
    events = []
    for message in messages:
        fields = {}
        for key, value in re.findall(
            r'([A-Za-z0-9_]+)=("(?:\\.|[^"\\])*"|\S+)',
            message,
        ):
            try:
                fields[key] = json.loads(value)
            except json.JSONDecodeError:
                continue
        if "event" in fields and (event_name is None or fields["event"] == event_name):
            events.append(fields)
    return events


# ---------------------------------------------------------------------------
# Parser: common options and top-level commands
# ---------------------------------------------------------------------------


class TestCommonOptions(unittest.TestCase):
    def test_verbose_short_flag(self):
        args = _parse(["-v", "otbr-cli", "router-table"])
        self.assertTrue(args.verbose)

    def test_debug_long_flag(self):
        args = _parse(["--debug", "otbr-cli", "router-table"])
        self.assertTrue(args.debug)

    def test_log_thread_secrets_flag(self):
        args, _extras = _parse_known(
            ["--log-thread-secrets", "otbr-restapi", "devices", "list"]
        )
        self.assertTrue(args.log_thread_secrets)

    def test_output_and_datadir(self):
        args = _parse(["--output", "out.json", "--datadir",
                      "/tmp/td", "merge-dataset"])
        self.assertEqual(args.output, "out.json")
        self.assertEqual(args.datadir, "/tmp/td")

    def test_help_exits_zero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                td_cli.build_parser().parse_args(["--help"])
        self.assertEqual(cm.exception.code, 0)

    def test_no_command_is_error(self):
        with self.assertRaises(SystemExit) as cm:
            _parse([])
        self.assertNotEqual(cm.exception.code, 0)


class TestTopLevelCommands(unittest.TestCase):
    def test_otbr_cli_command(self):
        args = _parse(["otbr-cli", "router-table"])
        self.assertEqual(args.command, "otbr-cli")
        self.assertEqual(args.cli_command, "router-table")

    def test_otbr_restapi_command(self):
        args = _parse(["otbr-restapi", "download"])
        self.assertEqual(args.command, "otbr-restapi")
        self.assertEqual(args.restapi_command, "download")

    def test_mdns_without_scope_does_not_select_default_scope(self):
        args = _parse(["mdns"])
        self.assertEqual(args.command, "mdns")
        self.assertIsNone(args.mdns_scope)
        self.assertIsNone(args.browse_timeout)
        self.assertFalse(args.haptcp)
        self.assertFalse(args.mattertcpsupported)

    def test_process_eve_command(self):
        args = _parse(["process-eve"])
        self.assertEqual(args.command, "process-eve")

    def test_health_process_dataset_command(self):
        args, extras = _parse_known(
            ["health", "process-dataset", "--dataset", "otbr_cli_diagnostics_fetch"]
        )
        self.assertEqual(args.command, "health")
        self.assertEqual(args.health_command, "process-dataset")
        self.assertEqual(extras, ["--dataset", "otbr_cli_diagnostics_fetch"])

    def test_merge_dataset_command(self):
        args = _parse(["merge-dataset"])
        self.assertEqual(args.command, "merge-dataset")

    def test_webserver_module_defaults(self):
        parser = td_webserver.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.port, 9165)

    def test_webserver_module_accepts_file_cache_max_age(self):
        parser = td_webserver.build_parser()
        args = parser.parse_args(["--file-cache-max-age", "120"])
        self.assertEqual(args.file_cache_max_age, 120)

    def test_webserver_module_rejects_negative_file_cache_max_age(self):
        parser = td_webserver.build_parser()
        with self.assertRaises(SystemExit):
            parser.parse_args(["--file-cache-max-age", "-1"])

    def test_webserver_module_cli_cache_max_age_overrides_env(self):
        parser = td_webserver.build_parser()
        with patch.dict(os.environ, {"TD_FILE_CACHE_MAX_AGE": "600"}, clear=True):
            args = parser.parse_args(["--file-cache-max-age", "42"])
            value, source = td_webserver._resolve_file_cache_max_age(args, parser)
        self.assertEqual(value, 42)
        self.assertEqual(source, "cli")

    def test_webserver_device_actions_default_to_enabled(self):
        with patch.dict(os.environ, {}, clear=True):
            parser = td_webserver.build_parser()
            args = parser.parse_args([])
            enabled, reset_enabled = td_webserver._resolve_device_action_enablement(
                args, parser
            )
        self.assertTrue(enabled)
        self.assertTrue(reset_enabled)

    def test_webserver_device_actions_accept_boolean_environment_values(self):
        for value, expected in (
            ("1", True), ("TrUe", True), (" YES ", True), ("on", True),
            ("0", False), ("FALSE", False), (" no ", False), ("Off", False),
        ):
            with self.subTest(value=value), patch.dict(
                os.environ,
                {td_webserver.TD_DEVICE_ACTIONS_ENABLED_ENV_NAME: value},
                clear=True,
            ):
                parser = td_webserver.build_parser()
                args = parser.parse_args([])
                enabled, reset_enabled = td_webserver._resolve_device_action_enablement(
                    args, parser
                )
                self.assertEqual(enabled, expected)
                self.assertEqual(reset_enabled, expected)

    def test_webserver_blank_device_action_environment_values_are_unset(self):
        with patch.dict(
            os.environ,
            {
                td_webserver.TD_DEVICE_ACTIONS_ENABLED_ENV_NAME: " \t ",
                td_webserver.TD_DEVICE_RESET_ENABLED_ENV_NAME: "",
            },
            clear=True,
        ):
            parser = td_webserver.build_parser()
            args = parser.parse_args([])
            enabled, reset_enabled = td_webserver._resolve_device_action_enablement(
                args, parser
            )
        self.assertTrue(enabled)
        self.assertTrue(reset_enabled)

    def test_webserver_invalid_device_action_environment_value_fails_even_with_cli_override(self):
        with patch.dict(
            os.environ,
            {td_webserver.TD_DEVICE_RESET_ENABLED_ENV_NAME: "maybe"},
            clear=True,
        ):
            parser = td_webserver.build_parser()
            args = parser.parse_args(["--disable-device-actions"])
            with self.assertRaises(SystemExit):
                td_webserver._resolve_device_action_enablement(args, parser)

    def test_webserver_disable_switches_override_environment_and_parent_reset_gate(self):
        with patch.dict(
            os.environ,
            {
                td_webserver.TD_DEVICE_ACTIONS_ENABLED_ENV_NAME: "true",
                td_webserver.TD_DEVICE_RESET_ENABLED_ENV_NAME: "true",
            },
            clear=True,
        ):
            parser = td_webserver.build_parser()
            args = parser.parse_args(["--disable-device-actions"])
            self.assertEqual(
                td_webserver._resolve_device_action_enablement(args, parser),
                (False, False),
            )
            args = parser.parse_args(["--disable-device-reset"])
            self.assertEqual(
                td_webserver._resolve_device_action_enablement(args, parser),
                (True, False),
            )
            args = parser.parse_args([
                "--disable-device-actions", "--disable-device-reset",
            ])
            self.assertEqual(
                td_webserver._resolve_device_action_enablement(args, parser),
                (False, False),
            )

    def test_webserver_rejects_removed_positive_device_action_switches(self):
        parser = td_webserver.build_parser()
        for option in ("--enable-device-actions", "--enable-device-reset"):
            with self.subTest(option=option), self.assertRaises(SystemExit):
                parser.parse_args([option])

    def test_webserver_help_lists_only_disable_device_action_switches(self):
        parser = td_webserver.build_parser()
        help_text = parser.format_help()
        self.assertIn("--disable-device-actions", help_text)
        self.assertIn("--disable-device-reset", help_text)
        self.assertNotIn("--enable-device-actions", help_text)
        self.assertNotIn("--enable-device-reset", help_text)

    def test_addon_device_action_defaults_and_exports(self):
        repository_root = Path(__file__).resolve().parents[1]
        config_text = (repository_root / "addon_hobat" / "config.yaml").read_text(
            encoding="utf-8"
        )
        run_script = (repository_root / "addon_hobat" / "run.sh").read_text(
            encoding="utf-8"
        )

        self.assertIn("device_actions_enabled: true", config_text)
        self.assertIn("device_reset_enabled: true", config_text)
        self.assertIn("device_actions_enabled: bool", config_text)
        self.assertIn("device_reset_enabled: bool", config_text)
        self.assertIn(
            'TD_DEBUG_LEVEL: "list(DEBUG|INFO|WARNING|ERROR)?"', config_text
        )
        self.assertNotIn(
            "TD_DEBUG_LEVEL:",
            config_text.split("options:", 1)[1].split("schema:", 1)[0],
        )
        self.assertIn(
            'export TD_DEVICE_ACTIONS_ENABLED="$(bashio::config \'device_actions_enabled\')"',
            run_script,
        )
        self.assertIn(
            'export TD_DEVICE_RESET_ENABLED="$(bashio::config \'device_reset_enabled\')"',
            run_script,
        )
        self.assertIn(
            "if bashio::config.has_value 'TD_DEBUG_LEVEL'; then",
            run_script,
        )
        self.assertIn(
            'export TD_DEBUG_LEVEL="$(bashio::config \'TD_DEBUG_LEVEL\')"',
            run_script,
        )

    def test_addon_debug_level_schema_choices_are_optional(self):
        repository_root = Path(__file__).resolve().parents[1]
        config_text = (repository_root / "addon_hobat" / "config.yaml").read_text(
            encoding="utf-8"
        )
        schema_match = re.search(
            r'^  TD_DEBUG_LEVEL: "list\(([^)]+)\)\?"$',
            config_text,
            re.MULTILINE,
        )

        self.assertIsNotNone(schema_match)
        self.assertEqual(
            set(schema_match.group(1).split("|")),
            {"DEBUG", "INFO", "WARNING", "ERROR"},
        )
        options_block = config_text.split("options:", 1)[1].split("schema:", 1)[0]
        self.assertNotIn("TD_DEBUG_LEVEL", options_block)

    def test_addon_launcher_exports_configured_options(self):
        repository_root = Path(__file__).resolve().parents[1]
        run_script = repository_root / "addon_hobat" / "run.sh"
        launcher_stub = """
import os
print(os.environ.get("TD_DEBUG_LEVEL", "__UNSET__"))
print(os.environ["TD_DEVICE_ACTIONS_ENABLED"])
print(os.environ["TD_DEVICE_RESET_ENABLED"])
print(os.environ["TD_THREAD_WATCH_HOST"])
print(os.environ["TD_THREAD_WATCH_PORT"])
print(os.environ.get("TD_THREAD_WATCH_URI", "__UNSET__"))
print(os.environ.get("TD_SCHEDULER_DEVICE_LABEL_MODE", "__UNSET__"))
"""
        bash_stub = """
bashio::config.has_value() {
    [[ "$1" =~ ^(TD_DEBUG_LEVEL|scheduler_device_label_mode)$ && "${CONFIGURED:-0}" == 1 ]]
}
bashio::config() {
    case "$1" in
        TD_DEBUG_LEVEL) printf '%s' "$DEBUG_VALUE" ;;
        ot_rest_listen_addr) printf '127.0.0.1' ;;
        ot_rest_listen_port) printf '8081' ;;
        ha_matter_ws_host) printf '127.0.0.1' ;;
        ha_matter_ws_port) printf '5580' ;;
        thread_watch_host) printf 'watch.example' ;;
        thread_watch_port) printf '9191' ;;
        device_actions_enabled|device_reset_enabled) printf 'true' ;;
        scheduler_device_label_mode) printf 'report' ;;
    esac
}
APP_DIR="$1"
source "$2"
"""

        with tempfile.TemporaryDirectory() as temp_dir:
            app_dir = Path(temp_dir)
            (app_dir / "td_webserver.py").write_text(
                launcher_stub, encoding="utf-8"
            )
            for value in (None, "DEBUG", "INFO", "WARNING", "ERROR"):
                with self.subTest(value=value):
                    environment = os.environ.copy()
                    environment.pop("TD_DEBUG_LEVEL", None)
                    environment.pop("TD_SCHEDULER_DEVICE_LABEL_MODE", None)
                    for suffix in ("HOST", "PORT", "URI"):
                        environment.pop(f"TD_THREAD_WATCH_{suffix}", None)
                    environment["CONFIGURED"] = "0" if value is None else "1"
                    environment["DEBUG_VALUE"] = value or ""
                    completed = subprocess.run(
                        [
                            "bash",
                            "-c",
                            bash_stub,
                            "addon-launcher",
                            str(app_dir),
                            str(run_script),
                        ],
                        env=environment,
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=30,
                    )

                    output = completed.stdout.splitlines()
                    self.assertEqual(output[0], value or "__UNSET__")
                    self.assertEqual(
                        output[1:], ["true", "true", "watch.example", "9191", "__UNSET__",
                                     "__UNSET__" if value is None else "report"]
                    )


# ---------------------------------------------------------------------------
# Parser: nested command trees and passthrough extras
# ---------------------------------------------------------------------------


class TestOtbrCliParser(unittest.TestCase):
    def test_otbr_cli_without_subcommand_is_allowed(self):
        args = _parse(["otbr-cli"])
        self.assertEqual(args.command, "otbr-cli")
        self.assertIsNone(args.cli_command)

    def test_meshdiag_without_subcommand_is_allowed(self):
        args = _parse(["otbr-cli", "meshdiag"])
        self.assertEqual(args.cli_command, "meshdiag")
        self.assertIsNone(args.meshdiag_command)

    def test_networkdiag_without_subcommand_is_allowed(self):
        args = _parse(["otbr-cli", "networkdiag"])
        self.assertEqual(args.cli_command, "networkdiag")
        self.assertIsNone(args.networkdiag_command)

    def test_meshdiag_childip6(self):
        args = _parse(["otbr-cli", "meshdiag", "childip6"])
        self.assertEqual(args.cli_command, "meshdiag")
        self.assertEqual(args.meshdiag_command, "childip6")

    def test_networkdiag_topology_default_children(self):
        args = _parse(["otbr-cli", "networkdiag", "fetch-all"])
        self.assertEqual(args.cli_command, "networkdiag")
        self.assertEqual(args.networkdiag_command, "fetch-all")
        self.assertTrue(args.expand_children)
        self.assertFalse(args.children_ping_fallback)
        self.assertIs(args.multicast_nodes, True)

    def test_networkdiag_topology_children_no(self):
        args = _parse(["otbr-cli", "networkdiag",
                      "fetch-all", "--children-no"])
        self.assertFalse(args.expand_children)

    def test_networkdiag_topology_multicast_network(self):
        args = _parse(["otbr-cli", "networkdiag",
                      "multicast-network"])
        self.assertEqual(args.cli_command, "networkdiag")
        self.assertEqual(args.networkdiag_command,
                         "multicast-network")

    def test_networkdiag_topology_multicast_neighbors(self):
        args = _parse(["otbr-cli", "networkdiag",
                      "multicast-neighbors"])
        self.assertEqual(args.cli_command, "networkdiag")
        self.assertEqual(args.networkdiag_command,
                         "multicast-neighbors")

    def test_networkdiag_multicast_nodes(self):
        args = _parse(["otbr-cli", "networkdiag", "multicast-nodes", "--datadir", "/tmp/hobat"])
        self.assertEqual(args.networkdiag_command, "multicast-nodes")
        self.assertEqual(args.datadir, "/tmp/hobat")
        args = _parse(["otbr-cli", "networkdiag", "fetch-all", "--multicast-nodes"])
        self.assertIs(args.multicast_nodes, True)

    def test_networkdiag_multicast_nodes_opt_out(self):
        argv = ["otbr-cli", "networkdiag", "fetch-all", "--no-multicast-nodes"]
        self.assertIs(_parse(argv).multicast_nodes, False)
        with self.assertRaises(SystemExit):
            _parse([*argv, "--multicast-nodes"])

    def test_networkdiag_old_topology_command_no_longer_valid(self):
        with self.assertRaises(SystemExit):
            _parse(["otbr-cli", "networkdiag", "topology"])

    def test_otbr_cli_topology(self):
        args = _parse(["otbr-cli", "topology"])
        self.assertEqual(args.command, "otbr-cli")
        self.assertEqual(args.cli_command, "topology")
        self.assertFalse(args.children_ping_fallback)


class TestForwardingParsers(unittest.TestCase):
    def test_restapi_devices_extras_preserved(self):
        args, extras = _parse_known(
            ["otbr-restapi", "devices", "list"])
        self.assertEqual(args.restapi_command, "devices")
        self.assertEqual(extras, ["list"])

    def test_restapi_node_extras_preserved(self):
        args, extras = _parse_known(["otbr-restapi", "node", "get"])
        self.assertEqual(args.restapi_command, "node")
        self.assertEqual(extras, ["get"])

    def test_restapi_client_subcommand_is_removed(self):
        with self.assertRaises(SystemExit):
            _parse(["otbr-restapi", "client", "devices", "list"])

    def test_process_eve_extras_preserved(self):
        args, extras = _parse_known(["process-eve", "--input", "layout.json"])
        self.assertEqual(args.command, "process-eve")
        self.assertEqual(extras, ["--input", "layout.json"])

    def test_merge_dataset_extras_preserved(self):
        args, extras = _parse_known(
            ["merge-dataset", "--input1", "a.json", "--input2", "b.json"]
        )
        self.assertEqual(args.command, "merge-dataset")
        self.assertEqual(extras, ["--input1", "a.json", "--input2", "b.json"])


# ---------------------------------------------------------------------------
# Dispatch behavior
# ---------------------------------------------------------------------------


class TestDispatchOtbrCli(unittest.TestCase):
    def _dispatch(self, argv: list[str]) -> int:
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(argv)
        return td_cli.dispatch(args, extras, parser)

    def test_router_table_calls_module_main(self):
        with patch.object(td_cli.otbr_cli_router_table, "main", return_value=0) as m:
            rc = self._dispatch(["otbr-cli", "router-table"])
        m.assert_called_once_with([])
        self.assertEqual(rc, 0)

    def test_meshdiag_without_subcommand_prints_help(self):
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(["otbr-cli", "meshdiag"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.dispatch(args, extras, parser)
        self.assertEqual(rc, 0)
        self.assertIn("usage: td_cli otbr-cli meshdiag", buf.getvalue())

    def test_networkdiag_without_subcommand_prints_help(self):
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(["otbr-cli", "networkdiag"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.dispatch(args, extras, parser)
        self.assertEqual(rc, 0)
        self.assertIn("usage: td_cli otbr-cli networkdiag", buf.getvalue())

    def test_meshdiag_childip6_calls_module_main(self):
        with patch.object(
            td_cli.otbr_cli_meshdiag_childip6, "main", return_value=0
        ) as m:
            rc = self._dispatch(["otbr-cli", "meshdiag", "childip6"])
        m.assert_called_once_with([])
        self.assertEqual(rc, 0)

    def test_meshdiag_all_is_invalid_choice(self):
        with self.assertRaises(SystemExit):
            _parse(["otbr-cli", "meshdiag", "all"])

    def test_networkdiag_children_no_forwards_cno(self):
        with patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ) as m:
            rc = self._dispatch(
                ["otbr-cli", "networkdiag", "fetch-all", "--children-no"]
            )
        m.assert_called_once_with(
            [
                "fetch-all",
                "-cno",
                "--children-fetch-fast",
                "--children-fetch-detail-no",
                "--multicast-nodes",
            ]
        )
        self.assertEqual(rc, 0)

    def test_networkdiag_children_ping_fallback_is_forwarded_when_enabled(self):
        with patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ) as handler:
            rc = self._dispatch([
                "otbr-cli",
                "networkdiag",
                "fetch-all",
                "--children-ping-fallback",
            ])
        self.assertIn("--children-ping-fallback", handler.call_args.args[0])
        self.assertEqual(rc, 0)

    def test_router_table_none_return_keeps_compat_success(self):
        with patch.object(td_cli.otbr_cli_router_table, "main", return_value=None) as m:
            rc = self._dispatch(["otbr-cli", "router-table"])
        m.assert_called_once_with([])
        self.assertEqual(rc, 0)

    def test_router_table_non_int_return_is_internal_error(self):
        with patch.object(td_cli.otbr_cli_router_table, "main", return_value="bad") as m:
            rc = self._dispatch(["otbr-cli", "router-table"])
        m.assert_called_once_with([])
        self.assertEqual(rc, 1)

    def test_topology_calls_all_steps_in_required_order(self):
        order: list[str] = []

        def _mark(name: str):
            def _inner(_argv):
                order.append(name)
                return 0
            return _inner

        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", side_effect=_mark("thread-network-info")
        ) as m_thread_info, patch.object(
            td_cli.otbr_cli_router_table, "main", side_effect=_mark("router-table")
        ) as m_router_table, patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", side_effect=_mark("meshdiag-topology")
        ) as m_meshdiag_topology, patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", side_effect=lambda argv: _mark(
                f"networkdiag-{argv[0]}"
            )(argv)
        ) as m_networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable,
            "main",
            side_effect=_mark("meshdiag-routerneighbortable"),
        ) as m_meshdiag_neighbors, patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main", side_effect=_mark("meshdiag-childtable")
        ) as m_meshdiag_childtable:
            rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 0)
        self.assertEqual(
            order,
            [
                "thread-network-info",
                "router-table",
                "meshdiag-topology",
                "networkdiag-multicast-network",
                "networkdiag-fetch-all",
                "meshdiag-routerneighbortable",
                "meshdiag-childtable",
            ],
        )
        self.assertEqual(
            [
                m_thread_info.call_args_list,
                m_router_table.call_args_list,
                m_meshdiag_topology.call_args_list,
                m_networkdiag.call_args_list,
                m_meshdiag_neighbors.call_args_list,
                m_meshdiag_childtable.call_args_list,
            ],
            [
                [call([])],
                [call([])],
                [call([])],
                [call(["multicast-network"]), call(["fetch-all"])],
                [call([])],
                [call([])],
            ],
        )

    def test_topology_events_identify_all_seven_actual_steps(self):
        order: list[str] = []
        clock = iter(value for index in range(7) for value in (float(index), index + 0.01))

        def _mark(name: str):
            def _inner(argv):
                order.append(name)
                return 0
            return _inner

        with patch.object(td_cli.time, "monotonic", side_effect=lambda: next(clock)), \
             patch.object(
                 td_cli.otbr_cli_thread_network_info, "main",
                 side_effect=_mark("thread-network-info"),
             ), patch.object(
                 td_cli.otbr_cli_router_table, "main", side_effect=_mark("router-table")
             ), patch.object(
                 td_cli.otbr_cli_meshdiag_topology, "main",
                 side_effect=_mark("meshdiag topology"),
             ), patch.object(
                 td_cli.otbr_cli_networkdiag_topology, "main",
                 side_effect=lambda argv: _mark(f"networkdiag {argv[0]}")(argv),
             ), patch.object(
                 td_cli.otbr_cli_meshdiag_routerneighbortable, "main",
                 side_effect=_mark("meshdiag routerneighbortable"),
             ), patch.object(
                 td_cli.otbr_cli_meshdiag_childtable, "main",
                 side_effect=_mark("meshdiag childtable"),
             ), self.assertLogs(level="INFO") as captured:
            rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 0)
        expected = [
            "thread-network-info",
            "router-table",
            "meshdiag topology",
            "networkdiag multicast-network",
            "networkdiag fetch-all",
            "meshdiag routerneighbortable",
            "meshdiag childtable",
        ]
        self.assertEqual(order, expected)
        starts = _structured_events(captured.output, "step_start")
        ends = _structured_events(captured.output, "step_end")
        self.assertEqual([event["step"] for event in starts], expected)
        self.assertEqual([event["step"] for event in ends], expected)
        self.assertEqual([event["index"] for event in starts], list(range(1, 8)))
        self.assertEqual([event["index"] for event in ends], list(range(1, 8)))
        self.assertTrue(all(event["total"] == 7 for event in starts + ends))
        self.assertTrue(all(event["elapsed_ms"] == 10 for event in ends))
        summary, = _structured_events(captured.output, "workflow_summary")
        self.assertEqual(summary["steps_total"], 7)
        self.assertEqual(summary["steps_executed"], 7)
        self.assertEqual(summary["steps_not_run"], 0)
        self.assertEqual(summary["steps_nonzero"], 0)
        self.assertEqual(summary["exit_code"], 0)

    def test_topology_success_inside_caller_exception_is_logged_as_returned(self):
        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_router_table, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main", return_value=0
        ), self.assertLogs(level="INFO") as captured:
            try:
                raise ValueError("caller context")
            except ValueError:
                rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 0)
        starts = _structured_events(captured.output, "step_start")
        ends = _structured_events(captured.output, "step_end")
        self.assertEqual(len(starts), 7)
        self.assertEqual(len(ends), 7)
        self.assertTrue(all(event["state"] == "returned" for event in ends))
        self.assertTrue(all("error_type" not in event for event in ends))
        summary, = _structured_events(captured.output, "workflow_summary")
        self.assertEqual(summary["state"], "returned")
        self.assertEqual(summary["exit_code"], 0)
        self.assertEqual(summary["steps_executed"], 7)
        self.assertEqual(summary["steps_not_run"], 0)
        self.assertNotIn("error_type", summary)

    def test_topology_logs_every_nonzero_and_continues_after_step_exception(self):
        order: list[str] = []

        def run(name: str, result: int = 0):
            def _inner(_argv):
                order.append(name)
                return result
            return _inner

        def raise_at_meshdiag(_argv):
            order.append("meshdiag topology")
            raise RuntimeError("step failed")

        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", side_effect=run("thread-network-info", 4)
        ), patch.object(
            td_cli.otbr_cli_router_table, "main", side_effect=run("router-table", 7)
        ), patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", side_effect=raise_at_meshdiag
        ), patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main",
            side_effect=lambda argv: run(f"networkdiag {argv[0]}")(argv),
        ), patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main",
            side_effect=run("meshdiag routerneighbortable"),
        ), patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main",
            side_effect=run("meshdiag childtable"),
        ), self.assertLogs(level="INFO") as captured:
            rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 4)
        self.assertEqual(len(order), 7)
        self.assertEqual(order[-4:], [
            "networkdiag multicast-network",
            "networkdiag fetch-all",
            "meshdiag routerneighbortable",
            "meshdiag childtable",
        ])
        ends = _structured_events(captured.output, "step_end")
        self.assertEqual(len(ends), 7)
        self.assertEqual([event["rc"] for event in ends], [4, 7, 1, 0, 0, 0, 0])
        self.assertEqual(ends[2]["state"], "raised")
        failures = [
            line for line in captured.output
            if "topology step failed:" in line
        ]
        self.assertEqual(len(failures), 3)
        summary, = _structured_events(captured.output, "workflow_summary")
        self.assertEqual(summary["steps_total"], 7)
        self.assertEqual(summary["steps_executed"], 7)
        self.assertEqual(summary["steps_not_run"], 0)
        self.assertEqual(summary["steps_nonzero"], 3)
        self.assertEqual(summary["exit_code"], 4)

    def test_topology_first_step_system_exit_ends_step_and_reports_unrun_steps(self):
        with patch.object(
            td_cli.otbr_cli_thread_network_info,
            "main",
            wraps=td_cli.otbr_cli_thread_network_info.main,
        ) as first_step, patch.object(
            td_cli.otbr_cli_router_table, "main"
        ) as router_table, patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main"
        ) as meshdiag, patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main"
        ) as networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main"
        ) as neighbors, patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main"
        ) as childtable, self.assertLogs(level="INFO") as captured:
            with self.assertRaises(SystemExit) as raised:
                self._dispatch(["otbr-cli", "topology", "--unexpected-option"])

        self.assertEqual(raised.exception.code, 2)
        first_step.assert_called_once_with(["--unexpected-option"])
        for step in (router_table, meshdiag, networkdiag, neighbors, childtable):
            step.assert_not_called()
        starts = _structured_events(captured.output, "step_start")
        ends = _structured_events(captured.output, "step_end")
        self.assertEqual(len(starts), 1)
        self.assertEqual(len(ends), 1)
        self.assertEqual(ends[0]["state"], "raised")
        self.assertEqual(ends[0]["error_type"], "SystemExit")
        self.assertEqual(ends[0]["system_exit_code"], 2)
        self.assertNotIn("rc", ends[0])
        summary, = _structured_events(captured.output, "workflow_summary")
        self.assertEqual(summary["steps_total"], 7)
        self.assertEqual(summary["steps_executed"], 1)
        self.assertEqual(summary["steps_not_run"], 6)
        self.assertEqual(summary["steps_nonzero"], 1)
        self.assertEqual(summary["exit_code"], 2)
        self.assertEqual(summary["state"], "raised")

    def test_topology_later_step_system_exit_reports_prior_and_unrun_steps(self):
        exit_error = SystemExit(6)
        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", return_value=0
        ) as first_step, patch.object(
            td_cli.otbr_cli_router_table, "main", return_value=0
        ) as second_step, patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", side_effect=exit_error
        ) as exiting_step, patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main"
        ) as networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main"
        ) as neighbors, patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main"
        ) as childtable, self.assertLogs(level="INFO") as captured:
            with self.assertRaises(SystemExit) as raised:
                self._dispatch(["otbr-cli", "topology"])

        self.assertIs(raised.exception, exit_error)
        first_step.assert_called_once_with([])
        second_step.assert_called_once_with([])
        exiting_step.assert_called_once_with([])
        for step in (networkdiag, neighbors, childtable):
            step.assert_not_called()
        starts = _structured_events(captured.output, "step_start")
        ends = _structured_events(captured.output, "step_end")
        self.assertEqual([event["index"] for event in starts], [1, 2, 3])
        self.assertEqual([event["index"] for event in ends], [1, 2, 3])
        self.assertEqual(ends[2]["state"], "raised")
        self.assertEqual(ends[2]["system_exit_code"], 6)
        self.assertNotIn("rc", ends[2])
        summary, = _structured_events(captured.output, "workflow_summary")
        self.assertEqual(summary["steps_total"], 7)
        self.assertEqual(summary["steps_executed"], 3)
        self.assertEqual(summary["steps_not_run"], 4)
        self.assertEqual(summary["steps_nonzero"], 1)
        self.assertEqual(summary["exit_code"], 6)
        self.assertEqual(summary["state"], "raised")

    def test_topology_waits_for_each_step_to_persist_before_starting_next(self):
        events: list[str] = []

        def _persisting_step(name: str):
            def _inner(_argv):
                events.extend([f"collect:{name}", f"save:{name}", f"return:{name}"])
                return 0

            return _inner

        with patch.object(
            td_cli.otbr_cli_thread_network_info,
            "main",
            side_effect=_persisting_step("thread-network-info"),
        ), patch.object(
            td_cli.otbr_cli_router_table,
            "main",
            side_effect=_persisting_step("router-table"),
        ), patch.object(
            td_cli.otbr_cli_meshdiag_topology,
            "main",
            side_effect=_persisting_step("meshdiag-topology"),
        ), patch.object(
            td_cli.otbr_cli_networkdiag_topology,
            "main",
            side_effect=lambda argv: _persisting_step(f"networkdiag-{argv[0]}")(argv),
        ), patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable,
            "main",
            side_effect=_persisting_step("meshdiag-routerneighbortable"),
        ), patch.object(
            td_cli.otbr_cli_meshdiag_childtable,
            "main",
            side_effect=_persisting_step("meshdiag-childtable"),
        ):
            rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 0)
        names = [
            "thread-network-info",
            "router-table",
            "meshdiag-topology",
            "networkdiag-multicast-network",
            "networkdiag-fetch-all",
            "meshdiag-routerneighbortable",
            "meshdiag-childtable",
        ]
        self.assertEqual(
            events,
            [event for name in names for event in (f"collect:{name}", f"save:{name}", f"return:{name}")],
        )

    def test_topology_best_effort_runs_all_steps_on_failure(self):
        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", return_value=0
        ) as m_thread_info, patch.object(
            td_cli.otbr_cli_router_table, "main", return_value=4
        ) as m_router_table, patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", return_value=0
        ) as m_meshdiag_topology, patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ) as m_networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main", return_value=0
        ) as m_meshdiag_neighbors, patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main", return_value=0
        ) as m_meshdiag_childtable:
            rc = self._dispatch(["otbr-cli", "topology"])

        self.assertEqual(rc, 4)
        for mocked in (
            m_thread_info,
            m_router_table,
            m_meshdiag_topology,
            m_meshdiag_neighbors,
            m_meshdiag_childtable,
        ):
            mocked.assert_called_once_with([])
        self.assertEqual(
            m_networkdiag.call_args_list,
            [call(["multicast-network"]), call(["fetch-all"])],
        )

    def test_topology_forwards_datadir_to_every_step(self):
        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", return_value=0
        ) as m_thread_info, patch.object(
            td_cli.otbr_cli_router_table, "main", return_value=0
        ) as m_router_table, patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", return_value=0
        ) as m_meshdiag_topology, patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ) as m_networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main", return_value=0
        ) as m_meshdiag_neighbors, patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main", return_value=0
        ) as m_meshdiag_childtable:
            rc = self._dispatch(["--datadir", "/tmp/td", "otbr-cli", "topology"])

        self.assertEqual(rc, 0)
        expected_argv = ["--datadir", "/tmp/td"]
        for mocked in (
            m_thread_info,
            m_router_table,
            m_meshdiag_topology,
            m_meshdiag_neighbors,
            m_meshdiag_childtable,
        ):
            mocked.assert_called_once_with(expected_argv)
        self.assertEqual(
            m_networkdiag.call_args_list,
            [
                call(["--datadir", "/tmp/td", "multicast-network"]),
                call(["--datadir", "/tmp/td", "fetch-all"]),
            ],
        )

    def test_topology_forwards_child_ping_fallback_only_to_fetch_all(self):
        with patch.object(
            td_cli.otbr_cli_thread_network_info, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_router_table, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_meshdiag_topology, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_networkdiag_topology, "main", return_value=0
        ) as networkdiag, patch.object(
            td_cli.otbr_cli_meshdiag_routerneighbortable, "main", return_value=0
        ), patch.object(
            td_cli.otbr_cli_meshdiag_childtable, "main", return_value=0
        ):
            rc = self._dispatch([
                "otbr-cli", "topology", "--children-ping-fallback"
            ])

        self.assertEqual(rc, 0)
        self.assertEqual(
            networkdiag.call_args_list,
            [
                call(["multicast-network"]),
                call(["fetch-all", "--children-ping-fallback"]),
            ],
        )


class TestNetworkdiagModuleDispatch(unittest.TestCase):
    def test_fetch_all_forwards_command_options(self):
        with patch.object(
            otbr_cli_networkdiag_topology, "main_fetch_all", return_value=0
        ) as handler:
            rc = otbr_cli_networkdiag_topology.main(
                ["fetch-all", "--children-no"]
            )
        handler.assert_called_once_with(["--children-no"])
        self.assertEqual(rc, 0)

    def test_multicast_network_forwards_datadir(self):
        with patch.object(
            otbr_cli_networkdiag_topology, "main_multicast_network", return_value=0
        ) as handler:
            rc = otbr_cli_networkdiag_topology.main(
                ["--datadir", "/tmp/td", "multicast-network"]
            )
        handler.assert_called_once_with(["--datadir", "/tmp/td"])
        self.assertEqual(rc, 0)

    def test_multicast_neighbors_dispatches_to_handler(self):
        with patch.object(
            otbr_cli_networkdiag_topology, "main_multicast_neighbors", return_value=0
        ) as handler:
            rc = otbr_cli_networkdiag_topology.main(["multicast-neighbors"])
        handler.assert_called_once_with([])
        self.assertEqual(rc, 0)


class TestDispatchOtherCommands(unittest.TestCase):
    def _dispatch(self, argv: list[str]) -> int:
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(argv)
        return td_cli.dispatch(args, extras, parser)

    def test_mdns_builds_expected_argv(self):
        argv = [
            "mdns",
            "hap",
            "--browse-timeout",
            "3",
            "--haptcp",
            "--mattertcpsupported",
        ]
        with patch.object(td_cli.mdns_thread_scopes, "main", return_value=0) as m:
            rc = self._dispatch(argv)
        m.assert_called_once_with(
            ["hap", "--browse-timeout", "3.0", "--haptcp", "--mattertcpsupported"]
        )
        self.assertEqual(rc, 0)

    def test_mdns_operator_identity_before_scope_is_forwarded(self):
        with patch.object(td_cli.mdns_thread_scopes, "main", return_value=0) as collector:
            rc = self._dispatch(["mdns", "--ext-pan-id", "0x78B9775B001C1CBE", "matter"])
        self.assertEqual(rc, 0)
        collector.assert_called_once_with(["matter", "--ext-pan-id", "0x78B9775B001C1CBE"])

    def test_mdns_scope_snapshot_flag_is_forwarded(self):
        with patch.object(td_cli.mdns_thread_scopes, "main", return_value=0) as collector:
            rc = self._dispatch(["mdns", "thread", "--write-scope-snapshots"])
        self.assertEqual(rc, 0)
        collector.assert_called_once_with(["thread", "--write-scope-snapshots"])

    def test_restapi_download_forwards_extras(self):
        argv = [
            "otbr-restapi",
            "download",
            "--url",
            "http://localhost:8080/api/v1/diagnostics",
        ]
        with patch.object(td_cli.otbr_restapi_download, "main", return_value=0) as m:
            rc = self._dispatch(argv)
        m.assert_called_once_with(
            ["--url", "http://localhost:8080/api/v1/diagnostics"])
        self.assertEqual(rc, 0)

    def test_restapi_actions_without_subcommand_prints_help(self):
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(["otbr-restapi", "actions"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.dispatch(args, extras, parser)
        self.assertEqual(rc, 0)
        self.assertIn("usage:", buf.getvalue())
        self.assertIn("{list,get,enqueue}", buf.getvalue())

    def test_restapi_node_without_subcommand_prints_help(self):
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(["otbr-restapi", "node"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.dispatch(args, extras, parser)
        self.assertEqual(rc, 0)
        self.assertIn("usage:", buf.getvalue())
        self.assertIn("{get,state,dataset}", buf.getvalue())

    def test_restapi_devices_without_subcommand_prints_help(self):
        parser = td_cli.build_parser()
        args, extras = parser.parse_known_args(["otbr-restapi", "devices"])
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.dispatch(args, extras, parser)
        self.assertEqual(rc, 0)
        self.assertIn("usage:", buf.getvalue())
        self.assertIn("{list,get,fetch,clear}", buf.getvalue())

    def test_restapi_devices_list_dispatches_to_restapi_cli(self):
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(["otbr-restapi", "devices", "list"])
        m.assert_called_once_with(["devices", "list"])
        self.assertEqual(rc, 0)

    def test_restapi_diagnostics_fetch_all_dispatches(self):
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(
                ["otbr-restapi", "diagnostics", "fetch-all", "--preset", "recommended"]
            )
        m.assert_called_once_with(
            ["diagnostics", "fetch-all", "--preset", "recommended"]
        )
        self.assertEqual(rc, 0)

    def test_restapi_child_diagnostics_controls_are_forwarded(self):
        argv = [
            "otbr-restapi",
            "diagnostics",
            "fetch-all",
            "--children-fetch-fast-no",
            "--children-fetch-detail",
            "--child-task-timeout",
            "25",
            "--child-poll-timeout",
            "30",
        ]
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(argv)

        m.assert_called_once_with(argv[1:])
        self.assertEqual(rc, 0)

    def test_restapi_global_host_forwarded_before_resource(self):
        """Global --host must appear before the resource name in forwarded argv."""
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(
                ["otbr-restapi", "--host", "192.168.1.1", "devices", "list"]
            )
        forwarded = m.call_args[0][0]
        self.assertIn("--host", forwarded)
        self.assertIn("devices", forwarded)
        self.assertLess(forwarded.index("--host"), forwarded.index("devices"))
        self.assertEqual(rc, 0)

    def test_restapi_raw_flag_forwarded(self):
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(["otbr-restapi", "--raw", "devices", "list"])
        forwarded = m.call_args[0][0]
        self.assertIn("--raw", forwarded)
        self.assertLess(forwarded.index("--raw"), forwarded.index("devices"))
        self.assertEqual(rc, 0)

    def test_restapi_secret_log_override_is_forwarded(self):
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as m:
            rc = self._dispatch(
                ["otbr-restapi", "--log-thread-secrets", "devices", "list"]
            )
        forwarded = m.call_args.args[0]
        self.assertIn("--log-thread-secrets", forwarded)
        self.assertLess(
            forwarded.index("--log-thread-secrets"), forwarded.index("devices")
        )
        self.assertEqual(rc, 0)

    def test_restapi_download_secret_log_override_is_forwarded(self):
        with patch.object(td_cli.otbr_restapi_download, "main", return_value=0) as m:
            rc = self._dispatch(
                ["otbr-restapi", "--log-thread-secrets", "download"]
            )
        forwarded = m.call_args.args[0]
        self.assertIn("--log-thread-secrets", forwarded)
        self.assertEqual(rc, 0)

    def test_restapi_all_global_options_forwarded_before_resource(self):
        argv = [
            "otbr-restapi",
            "--host", "192.168.1.2",
            "--port", "9090",
            "--base-url", "http://otbr.test:8081",
            "--timeout", "12",
            "--accept", "application/json",
            "--output", "result.json",
            "--datadir", "/tmp/td-rest",
            "--raw",
            "--poll-interval", "0.5",
            "--poll-timeout", "40",
            "--no-progress",
            "--no-auto-output",
            "--debug",
            "--log-thread-secrets",
            "--lab",
            "devices", "list",
        ]
        with patch.object(td_cli.otbr_restapi_cli, "main", return_value=0) as mocked_main:
            rc = self._dispatch(argv)

        forwarded = mocked_main.call_args.args[0]
        resource_index = forwarded.index("devices")
        for option in (
            "--host",
            "--port",
            "--base-url",
            "--timeout",
            "--accept",
            "--output",
            "--datadir",
            "--raw",
            "--poll-interval",
            "--poll-timeout",
            "--no-progress",
            "--no-auto-output",
            "--debug",
            "--log-thread-secrets",
            "--lab",
        ):
            self.assertIn(option, forwarded)
            self.assertLess(forwarded.index(option), resource_index)
        self.assertEqual(rc, 0)

    def test_restapi_frontend_exposes_all_subordinate_global_options(self):
        frontend_parser = td_cli._find_child_subparser(
            td_cli.build_parser(), "otbr-restapi"
        )
        self.assertIsNotNone(frontend_parser)
        subordinate_parser = td_cli.otbr_restapi_cli.build_parser()

        frontend_options = {
            option
            for action in frontend_parser._actions
            for option in action.option_strings
        }
        subordinate_options = {
            option
            for action in subordinate_parser._actions
            for option in action.option_strings
        }

        self.assertEqual(subordinate_options - frontend_options, set())

    def test_process_eve_forwards_extras(self):
        argv = ["process-eve", "--input", "layout.evethreadlayout"]
        with patch.object(td_cli.eve_process, "main", return_value=0) as m:
            rc = self._dispatch(argv)
        m.assert_called_once_with(["--input", "layout.evethreadlayout"])
        self.assertEqual(rc, 0)

    def test_health_process_dataset_forwards_datadir_and_extras(self):
        argv = [
            "--datadir", "/tmp/td", "health", "process-dataset",
            "--dataset", "otbr_cli_diagnostics_fetch", "--json",
        ]
        with patch.object(td_cli.td_health_cli, "main", return_value=0) as mocked_main:
            rc = self._dispatch(argv)
        mocked_main.assert_called_once_with(
            ["--datadir", "/tmp/td", "process-dataset", "--dataset", "otbr_cli_diagnostics_fetch", "--json"]
        )
        self.assertEqual(rc, 0)

    def test_merge_dataset_forwards_extras(self):
        argv = ["merge-dataset", "--input1", "a.json"]
        with patch.object(td_cli.merge_dataset, "main", return_value=0) as m:
            rc = self._dispatch(argv)
        m.assert_called_once_with(["--input1", "a.json"])
        self.assertEqual(rc, 0)

    def test_webserver_module_accepts_host_port(self):
        with patch.object(td_webserver, "main", return_value=0) as m:
            rc = td_webserver.main(["--host", "0.0.0.0", "--port", "9090"])
        self.assertEqual(rc, 0)


# ---------------------------------------------------------------------------
# main() integration
# ---------------------------------------------------------------------------


class TestMain(unittest.TestCase):
    def test_file_log_destination_and_cleanup_across_invocations(self):
        with tempfile.TemporaryDirectory() as base:
            first, second, fallback = (Path(base) / name for name in ("first", "second", "env"))
            for path in (first, second, fallback):
                path.mkdir()
            root = logging.getLogger()
            handlers = list(root.handlers)

            def run(*_):
                logging.basicConfig()
                td_cli.thread_watch_cli.configure_logging(
                    td_cli.argparse.Namespace(debug=False), td_cli.build_parser(),
                )
                self.assertEqual(len(root.handlers), len(handlers) + 1)
                logging.warning("command log")
                print('{"json":true}')
                print("direct progress", file=sys.stderr)
                return 0

            with patch.dict(os.environ, {"TD_LOG_TO_FILE": "1", "TD_DATA_DIR": str(fallback)}):
                for target, argv in (
                    (first, ["thread-watch", "devices", "fetch-all", "--datadir", str(first)]),
                    (second, ["--datadir", str(second), "thread-watch", "devices", "fetch-all",
                              "--datadir", str(first)]),
                    (fallback, ["thread-watch", "devices"]),
                ):
                    out, err = io.StringIO(), io.StringIO()
                    with patch.object(td_cli, "dispatch", side_effect=run), redirect_stdout(out), redirect_stderr(err):
                        self.assertEqual(td_cli.main(argv), 0)
                    self.assertEqual(out.getvalue(), '{"json":true}\n')
                    self.assertEqual(err.getvalue(), "direct progress\n")
                    self.assertEqual(root.handlers, handlers)
                    text = (target / "td-cli.log").read_text()
                    self.assertEqual(text.count("command log"), 1)
                    self.assertNotIn("direct progress", text)
                    self.assertNotIn('{"json":true}', text)

                for error in (SystemExit(0), KeyboardInterrupt()):
                    with patch.object(td_cli, "dispatch", side_effect=error), redirect_stderr(io.StringIO()):
                        if isinstance(error, SystemExit):
                            with self.assertRaises(SystemExit):
                                td_cli.main(["thread-watch", "devices"])
                        else:
                            self.assertEqual(td_cli.main(["thread-watch", "devices"]), 130)
                    self.assertEqual(root.handlers, handlers)

    def test_file_log_help_opt_out_and_missing_directory(self):
        with tempfile.TemporaryDirectory() as base:
            missing = Path(base) / "missing"
            with patch.object(td_cli, "dispatch", return_value=7):
                results = []
                for flag in ("0", "1"):
                    out, err = io.StringIO(), io.StringIO()
                    with patch.dict(os.environ, {"TD_LOG_TO_FILE": flag}), redirect_stdout(out), redirect_stderr(err):
                        results.append((td_cli.main(["--datadir", str(missing), "thread-watch", "devices"]), out.getvalue()))
                    self.assertEqual("record not written" in err.getvalue(), flag == "1")
                self.assertEqual(results, [(7, ""), (7, "")])
                self.assertFalse(missing.exists())
            with patch.dict(os.environ, {"TD_LOG_TO_FILE": "invalid"}), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                self.assertEqual(td_cli.main(["--datadir", base, "--help"]), 0)
                with self.assertRaises(SystemExit) as caught:
                    td_cli.main(["--datadir", base, "thread-watch", "devices"])
                self.assertEqual(caught.exception.code, 2)
            self.assertFalse((Path(base) / "td-cli.log").exists())

    def test_main_no_argv_prints_help_and_returns_zero(self):
        with patch.object(td_cli, "build_parser") as mock_build:
            parser = td_cli.build_parser()
            mock_build.return_value = parser
            with patch.object(parser, "print_help") as help_mock:
                rc = td_cli.main([])
        help_mock.assert_called_once_with()
        self.assertEqual(rc, 0)

    def test_main_debug_flag_sets_root_logger_debug(self):
        logging.getLogger().setLevel(logging.INFO)
        with patch.object(td_cli.otbr_cli_router_table, "main", return_value=0):
            td_cli.main(["--debug", "otbr-cli", "router-table"])
        self.assertEqual(logging.getLogger().level, logging.DEBUG)

    def test_environment_log_levels_are_trimmed_and_case_insensitive(self):
        expected_levels = {
            "  dEbUg ": logging.DEBUG,
            " info ": logging.INFO,
            "Warning": logging.WARNING,
            " error  ": logging.ERROR,
        }
        for value, expected in expected_levels.items():
            with self.subTest(value=value), patch.dict(os.environ, {"TD_DEBUG_LEVEL": value}):
                with patch.object(td_cli, "dispatch", return_value=0):
                    with redirect_stdout(io.StringIO()):
                        self.assertEqual(td_cli.main(["otbr-cli", "router-table"]), 0)
                self.assertEqual(logging.getLogger().level, expected)

    def test_default_log_level_is_info(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            td_cli, "dispatch", return_value=0
        ):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(td_cli.main(["otbr-cli", "router-table"]), 0)
        self.assertEqual(logging.getLogger().level, logging.INFO)

    def test_invalid_environment_log_level_fails_before_dispatch(self):
        for value in ("", "   ", "verbose", "10"):
            with self.subTest(value=value), patch.dict(os.environ, {"TD_DEBUG_LEVEL": value}):
                with patch.object(td_cli, "dispatch") as dispatch:
                    with self.assertRaises(SystemExit) as error:
                        td_cli.main(["otbr-cli", "router-table"])
                self.assertEqual(error.exception.code, 2)
                dispatch.assert_not_called()

    def test_explicit_switches_override_environment_and_debug_wins(self):
        cases = (
            (["--debug"], logging.DEBUG),
            (["--verbose"], logging.INFO),
            (["--verbose", "--debug"], logging.DEBUG),
        )
        for switches, expected in cases:
            with self.subTest(switches=switches), patch.dict(
                os.environ, {"TD_DEBUG_LEVEL": "invalid"}
            ), patch.object(td_cli, "dispatch", return_value=0):
                with redirect_stdout(io.StringIO()):
                    self.assertEqual(
                        td_cli.main(switches + ["otbr-cli", "router-table"]), 0
                    )
                self.assertEqual(logging.getLogger().level, expected)

    def test_webserver_invalid_environment_level_fails_before_startup(self):
        with patch.dict(os.environ, {"TD_DEBUG_LEVEL": "not-a-level"}), patch.object(
            td_webserver.aiohttp.web, "run_app"
        ) as run_app:
            with self.assertRaises(SystemExit) as error:
                td_webserver.main(["--port", "0"])

        self.assertEqual(error.exception.code, 2)
        run_app.assert_not_called()

    def test_webserver_debug_switch_overrides_invalid_environment(self):
        with patch.dict(os.environ, {"TD_DEBUG_LEVEL": "bad"}), patch.object(
            td_webserver.aiohttp.web, "run_app"
        ) as run_app:
            self.assertEqual(td_webserver.main(["--debug", "--port", "0"]), 0)

        run_app.assert_called_once()
        self.assertEqual(logging.getLogger().level, logging.DEBUG)

    def test_main_typo_restapi_subcommand_prints_help_and_returns_zero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.main(["otbr-restapi", "device"])
        self.assertEqual(rc, 0)
        self.assertIn("usage: td_cli otbr-restapi", buf.getvalue())

    def test_main_typo_meshdiag_subcommand_prints_help_and_returns_zero(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = td_cli.main(["otbr-cli", "meshdiag", "topologg"])
        self.assertEqual(rc, 0)
        self.assertIn("usage: td_cli otbr-cli meshdiag", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
