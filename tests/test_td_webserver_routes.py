from __future__ import annotations

import errno
import asyncio
import os
import socket
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import td_webserver
import td_logging
import thread_watch_cli
import util_data
import pytest
from aiohttp.test_utils import TestClient, TestServer
from td_const import THREAD_WATCH_DEVICES_FILENAME
from util_data import network_scope_path
from webserver_test_support import cleanup_webserver_state


@pytest.mark.parametrize(("option", "expected"), [("true", "1"), ("false", "0")])
def test_addon_exports_file_log_option_to_server_and_child(tmp_path, option, expected):
    launcher = Path(td_webserver.__file__).parent.parent / "addon_hobat" / "run.sh"
    (tmp_path / "record_env.py").write_text("""
import os, subprocess, sys
print(os.environ['TD_LOG_TO_FILE'], flush=True)
subprocess.run([sys.executable, '-c',
                'import os; print(os.environ["TD_LOG_TO_FILE"])'], check=True)
""")
    bashio = """
bashio::config() {
    if [[ "$1" == log_to_file ]]; then printf '%s' "$LOG_TO_FILE_TEST"; fi
}
bashio::config.has_value() { return 1; }
source "$1"
"""
    output = subprocess.run(
        ["bash", "-c", bashio, "bash", str(launcher)],
        env={**os.environ, "APP_DIR": str(tmp_path), "SCRIPT_NAME": "record_env.py",
             "LOG_TO_FILE_TEST": option},
        text=True, capture_output=True, check=True, timeout=10,
    )
    assert output.stdout == f"{expected}\n{expected}\n"


def test_unmounted_docker_default_keeps_file_logging_out_of_static_root(
    monkeypatch, tmp_path, caplog, capsys,
):
    app_src = tmp_path / "src"
    app_src.mkdir()
    monkeypatch.chdir(app_src)
    monkeypatch.setattr(td_logging, "__file__", str(app_src / "td_logging.py"))
    monkeypatch.setattr(td_webserver, "__file__", str(app_src / "td_webserver.py"))
    monkeypatch.setattr(util_data, "TD_DATA_DIR_DOCKER_DEFAULT", str(tmp_path / "unmounted"))
    monkeypatch.setenv("TD_LOG_TO_FILE", "1")
    monkeypatch.delenv("TD_DATA_DIR", raising=False)
    monkeypatch.setattr(td_webserver.aiohttp.web, "run_app", lambda *a, **kw: None)
    assert td_webserver.main(["--port", "0"]) == 0
    assert "Starting tdash webserver dashboard" in caplog.text
    assert capsys.readouterr().err.count("refusing to write under the web static root") == 1
    assert list((app_src / "data").iterdir()) == []


def test_static_mount_does_not_serve_routine_logs(monkeypatch, tmp_path):
    static_root = tmp_path / "static"
    (static_root / "nested").mkdir(parents=True)
    (static_root / "nested" / "asset.txt").write_text("allowed")
    for name in td_logging.ROUTINE_LOG_NAMES:
        (static_root / "nested" / name).write_text("private")
    monkeypatch.setattr(td_webserver, "__file__", str(static_root / "td_webserver.py"))
    monkeypatch.setenv("TD_LOG_TO_FILE", "0")
    with patch.object(td_webserver.aiohttp.web, "run_app") as run_app:
        assert td_webserver.main(["--datadir", str(tmp_path), "--port", "0"]) == 0
    async def fetch():
        async with TestClient(TestServer(run_app.call_args.args[0])) as client:
            for name in sorted(td_logging.ROUTINE_LOG_NAMES):
                async with client.get(f"/nested/{name}") as response:
                    assert response.status == 404
            async with client.get("/nested/asset.txt") as response:
                assert response.status == 200 and await response.text() == "allowed"
    asyncio.run(fetch())


@pytest.mark.parametrize("secret_mode", [False, True])
def test_real_cli_relay_and_device_action_have_distinct_file_output(
    monkeypatch, tmp_path, caplog, secret_mode,
):
    source = Path(td_webserver.__file__).parent
    fake_source = tmp_path / "src"
    fake_source.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    (fake_source / "td_cli.py").write_text("""
import logging, sys
from argparse import ArgumentParser, Namespace
from pathlib import Path
from td_logging import CLI_LOG_NAME, configure_logging, routine_file_logging
configure_logging(Namespace(), ArgumentParser())
with routine_file_logging(Path(sys.argv[2]), CLI_LOG_NAME):
    if 'device-action' in sys.argv:
        print('device-action output')
    elif '--log-thread-secrets' in sys.argv:
        logging.warning('OPAQUE_MARKER', extra={'td_file_omit': True})
        print('OPAQUE_MARKER')
    else:
        logging.warning('child log marker')
        print('child JSON stdout')
        print('child direct stderr', file=sys.stderr)
""")
    monkeypatch.setenv("PYTHONPATH", str(source))
    monkeypatch.delenv("TD_LOG_TO_FILE", raising=False)
    monkeypatch.setattr(td_webserver, "__file__", str(fake_source / "td_webserver.py"))
    args = ["--log-thread-secrets"] if secret_mode else ["normal"]

    async def jobs():
        assert await td_webserver.run_td_cli(args, data, timeout_s=5) == 0
        rc, stdout, stderr, _ = await td_webserver.run_device_action_cli(
            ["device-action"], data, timeout_s=5,
        )
        assert (rc, stdout, stderr) == (0, b"device-action output\n", b"")

    monkeypatch.setattr(td_webserver.aiohttp.web, "run_app", lambda *a, **kw: asyncio.run(jobs()))
    caplog.set_level("INFO")
    assert td_webserver.main(["--datadir", str(data), "--port", "0"]) == 0
    parent = (data / "td-web-server.log").read_text()
    child_path = data / "td-cli.log"
    assert "Starting tdash webserver dashboard" in parent
    assert "device-action output" not in parent
    if secret_mode:
        assert "td_cli stdout: OPAQUE_MARKER" in caplog.text
        assert "td_cli stderr:" in caplog.text
        assert "OPAQUE_MARKER" not in parent
        assert not child_path.exists()
    else:
        child = child_path.read_text()
        assert "child log marker" in child
        assert "child JSON stdout" not in child and "child direct stderr" not in child
        assert "td_cli stdout: child JSON stdout" in parent
        assert "td_cli stderr:" in parent and "child direct stderr" in parent
        assert parent.count("child log marker") == 1


class WebServerStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.argv = ["--datadir", self._tmpdir.name, "--port", "9165"]

    def test_occupied_port_returns_error_without_retry(self) -> None:
        for port, alternative in ((9165, 9166), (65535, 65534)):
            with self.subTest(port=port):
                with (
                    patch.object(td_webserver, "configure_logging"),
                    patch.object(
                        td_webserver.aiohttp.web,
                        "run_app",
                        side_effect=OSError(errno.EADDRINUSE, "Address already in use"),
                    ) as run_app,
                    self.assertLogs(level="INFO") as logs,
                ):
                    rc = td_webserver.main([
                        "--datadir", self._tmpdir.name,
                        "--host", "0.0.0.0", "--port", str(port),
                    ])

                self.assertEqual(rc, 1)
                run_app.assert_called_once()
                output = "\n".join(logs.output)
                self.assertIn(f"Port {port} is already in use", output)
                self.assertIn("0.0.0.0", output)
                self.assertIn(f"--port {alternative}", output)
                self.assertNotIn("Serving at", output)

    def test_other_os_errors_are_not_hidden(self) -> None:
        error = OSError(errno.EACCES, "Permission denied")
        with (
            patch.object(td_webserver, "configure_logging"),
            patch.object(td_webserver.aiohttp.web, "run_app", side_effect=error),
            self.assertRaises(OSError) as raised,
        ):
            td_webserver.main(self.argv)

        self.assertIs(raised.exception, error)

    def test_normal_shutdown_returns_success(self) -> None:
        with (
            patch.object(td_webserver, "configure_logging"),
            patch.object(td_webserver.aiohttp.web, "run_app") as run_app,
        ):
            self.assertEqual(td_webserver.main(self.argv), 0)

        run_app.assert_called_once()
        self.assertEqual(run_app.call_args.kwargs["port"], 9165)

    def test_action_cost_factor_environment_applies_at_startup(self) -> None:
        with (
            patch.dict(os.environ, {"TD_ACTION_COST_FACTOR": "2.5"}),
            patch.object(td_webserver, "TD_ACTION_COST_FACTOR", 1.5),
            patch.object(td_webserver, "configure_logging"),
            patch.object(td_webserver.aiohttp.web, "run_app"),
        ):
            self.assertEqual(td_webserver.main(self.argv), 0)
            self.assertEqual(td_webserver.TD_ACTION_COST_FACTOR, 2.5)

    def test_invalid_action_cost_factor_prevents_startup(self) -> None:
        with (
            patch.dict(os.environ, {"TD_ACTION_COST_FACTOR": "1.0"}),
            patch.object(td_webserver, "configure_logging"),
            patch.object(td_webserver.aiohttp.web, "run_app") as run_app,
            self.assertRaises(SystemExit),
        ):
            td_webserver.main(self.argv)
        run_app.assert_not_called()

    def test_cli_occupied_port_exits_without_traceback(self) -> None:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            port = listener.getsockname()[1]
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(td_webserver.__file__).parent)
            env["TD_DEBUG_LEVEL"] = "INFO"
            result = subprocess.run(
                [
                    sys.executable, "-m", "td_webserver",
                    "--host", "127.0.0.1", "--port", str(port),
                    "--datadir", self._tmpdir.name,
                ],
                capture_output=True, text=True, timeout=30, env=env,
            )

        output = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, output)
        self.assertIn(f"Port {port} is already in use", output)
        self.assertIn("different --port", output)
        self.assertNotIn("Traceback", output)
        self.assertNotIn("Serving at", output)


class WebServerRouteTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.addAsyncCleanup(cleanup_webserver_state)
        self.data_dir = Path(self._tmpdir.name)
        self.data_content = b'{"cached": true}'
        (self.data_dir / "Eve Thread Network Layout.evethreadlayout").write_bytes(
            self.data_content
        )

        with (
            patch.object(td_webserver.aiohttp.web, "run_app") as run_app,
            patch.dict(os.environ, {"TD_SCHEDULER_ENABLED": "0", "TD_SCHEDULER_KEEP_DAYS": "10"}),
        ):
            td_webserver.main(["--datadir", str(self.data_dir), "--port", "0"])

        app = run_app.call_args.args[0]
        self.client = TestClient(TestServer(app))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def test_data_route_does_not_serve_routine_logs(self) -> None:
        for name in sorted(td_logging.ROUTINE_LOG_NAMES):
            (self.data_dir / name).write_text("private")
            response = await self.client.get(f"/api/data/{name}")
            self.assertEqual(response.status, 404)

    async def test_root_redirects_to_dashboard(self) -> None:
        response = await self.client.get("/", allow_redirects=False)

        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers["Location"], "/tdash.html")

    async def test_scheduler_status_is_read_only_and_disabled_mutations_conflict(self) -> None:
        response = await self.client.get("/api/scheduler")
        status = await response.json()
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertFalse(status["enabled"])
        self.assertEqual(status["keep_days"], 10)
        self.assertIsNone(status["next_run"])
        for path, method, payload, expected in (
            ("/api/scheduler", "PATCH", {"paused": True}, 409),
            ("/api/scheduler", "PATCH", {"paused": 1}, 400),
            ("/api/scheduler/run", "POST", {"quick": "true"}, 400),
            ("/api/scheduler/run", "POST", {"quick": True, "datadir": "."}, 400),
            ("/api/scheduler/run", "POST", {}, 409),
            ("/api/health/purge", "POST", {}, 400),
        ):
            reply = await self.client.request(method, path, json=payload)
            self.assertEqual(reply.status, expected)
            self.assertEqual(reply.headers["Cache-Control"], "no-store")
            self.assertIn("error", await reply.json())
        self.assertEqual((await (await self.client.get("/api/jobs")).json())["jobs"], [])

    async def test_manual_purge_uses_generic_cancellable_jobs_while_scheduler_disabled(self):
        async with td_webserver._get_source_lock("health"):
            reply = await self.client.post("/api/health/purge", json={"repack": True})
            self.assertEqual(reply.status, 202)
            job_id = (await reply.json())["job_id"]
            location = reply.headers["Location"]
            self.assertEqual(location, f"/api/job/{job_id}")
            self.assertEqual((await self.client.post("/api/health/purge", json={"repack": False})).status, 409)
            poll = await (await self.client.get(location)).json()
            self.assertEqual(poll["task"], "health-purge-repack")
            self.assertEqual(poll["kind"], "health")
            self.assertEqual(poll["progress"]["phase"], "waiting")
            task = td_webserver._job_runtime_registry[job_id].task
            self.assertEqual((await self.client.delete(location)).status, 202)
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
            self.assertEqual((await (await self.client.get(location)).json())["status"], "cancelled")

    async def test_static_dashboard_and_javascript_are_served(self) -> None:
        for path in ("/tdash.html", "/js/tdash-ui.js"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status, 200)
                self.assertTrue(await response.read())
                self.assertEqual(response.headers["Cache-Control"], "no-cache")

    async def test_data_api_serves_registered_static_snapshot(self) -> None:
        response = await self.client.get(
            "/api/data/Eve%20Thread%20Network%20Layout.evethreadlayout"
        )

        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), self.data_content)

    async def test_thread_watch_pair_serves_exact_bytes_and_304_only_after_validation(self) -> None:
        output = self.data_dir / THREAD_WATCH_DEVICES_FILENAME
        thread_watch_cli._publish(
            [{"type": "threadDevice", "threadWatch": {"name": "fixture"}}],
            output,
        )
        original = output.read_bytes()

        with patch.object(
            td_webserver, "read_thread_watch_pair", wraps=td_webserver.read_thread_watch_pair,
        ) as read_pair:
            response = await self.client.get(
                f"/api/data/{THREAD_WATCH_DEVICES_FILENAME.upper()}",
                headers={"Cache-Control": "only-if-cached, max-age=31536000"},
            )
        read_pair.assert_called_once_with(output)
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), original)
        etag = response.headers["ETag"]

        response = await self.client.get(
            f"/api/data/{THREAD_WATCH_DEVICES_FILENAME}",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(response.status, 304)

        companion_path = network_scope_path(output)
        companion_url = f"/api/data/{companion_path.name.upper()}"
        companion = await self.client.get(companion_url)
        self.assertEqual(companion.status, 200)
        self.assertEqual(await companion.read(), companion_path.read_bytes())
        companion_etag = companion.headers["ETag"]
        response = await self.client.get(companion_url, headers={"If-None-Match": companion_etag})
        self.assertEqual(response.status, 304)

        output.write_bytes(b'[{"changed":true}]')
        for url, digest in (
            (f"/api/data/{THREAD_WATCH_DEVICES_FILENAME}", etag),
            (companion_url, companion_etag),
        ):
            for headers in (
                {"If-None-Match": digest},
                {"If-Modified-Since": "Fri, 01 Jan 2100 00:00:00 GMT"},
            ):
                with self.subTest(url=url, headers=headers):
                    self.assertEqual((await self.client.get(url, headers=headers)).status, 409)

    async def test_thread_watch_cache_only_serves_old_pair_without_refresh(self) -> None:
        output = self.data_dir / THREAD_WATCH_DEVICES_FILENAME
        thread_watch_cli._publish([], output)
        companion = network_scope_path(output)
        os.utime(companion, (1, 1))

        with patch.object(
            td_webserver, "_dispatch_long_cost",
            new_callable=AsyncMock,
            return_value=td_webserver.aiohttp.web.Response(status=202),
        ) as dispatch:
            cached = await self.client.get(
                f"/api/data/{output.name}", headers={"Cache-Control": "only-if-cached"}
            )
            self.assertEqual(cached.status, 200)
            self.assertEqual(await cached.read(), output.read_bytes())
            sidecar = await self.client.get(
                f"/api/data/{companion.name}", headers={"Cache-Control": "no-cache"}
            )
            self.assertEqual(sidecar.status, 200)
            dispatch.assert_not_awaited()

            refresh = await self.client.get(
                f"/api/data/{output.name}", headers={"Cache-Control": "max-age=3600"}
            )
            self.assertEqual(refresh.status, 202)
            dispatch.assert_awaited_once()

    async def test_thread_watch_missing_or_invalid_companion_is_explicit_409(self) -> None:
        output = self.data_dir / THREAD_WATCH_DEVICES_FILENAME
        output.write_bytes(b"[]")
        response = await self.client.get(
            f"/api/data/{network_scope_path(output).name}",
            headers={"If-None-Match": '"anything"'},
        )
        self.assertEqual(response.status, 409)
        self.assertIn("missing-sidecar", await response.text())

        response = await self.client.get(
            f"/api/data/{THREAD_WATCH_DEVICES_FILENAME}",
            headers={
                "Cache-Control": "only-if-cached, max-age=31536000",
                "If-None-Match": '"anything"',
            },
        )
        self.assertEqual(response.status, 409)

    async def test_thread_watch_action_never_advertises_a_checkpoint(self) -> None:
        action = td_webserver.get_file_action(THREAD_WATCH_DEVICES_FILENAME)
        self.assertEqual(
            action.action,
            ["thread-watch", "--no-stdout-json", "devices", "fetch-all"],
        )
        checkpoint = thread_watch_cli.network_scope_path(
            self.data_dir / THREAD_WATCH_DEVICES_FILENAME
        ).with_suffix(".partial.json").name.lower()
        self.assertNotIn(checkpoint, td_webserver._CHECKPOINT_FILENAMES)
        self.assertEqual(
            td_webserver._build_checkpoint_poll_metadata(
                THREAD_WATCH_DEVICES_FILENAME, self.data_dir
            ),
            {},
        )

    async def test_data_api_preserves_canonical_border_router_snapshot_bytes(self) -> None:
        content = b'[{"isBorderRouter":false}]'
        filename = "td-otbr-cli-meshdiag-topology.json"
        (self.data_dir / filename).write_bytes(content)

        response = await self.client.get(f"/api/data/{filename}")

        self.assertEqual(response.status, 200)
        self.assertEqual(await response.read(), content)

    async def test_stricter_and_zero_request_ages_refresh_short_snapshots(self) -> None:
        filename = td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME
        file_path = self.data_dir / filename

        async def refresh(*args, **kwargs):
            file_path.write_bytes(b"replacement")
            return 0

        for header in ("max-age=1", "max-age=0", "no-cache"):
            with self.subTest(header=header):
                file_path.write_bytes(b"old")
                os.utime(file_path, (990, 990))
                with patch.object(td_webserver.time, "time", return_value=1000), patch.object(
                    td_webserver, "run_td_cli", side_effect=refresh
                ) as runner:
                    response = await self.client.get(
                        f"/api/data/{filename}", headers={"Cache-Control": header}
                    )
                    self.assertEqual(response.status, 200)
                    self.assertEqual(await response.read(), b"replacement")
                runner.assert_awaited_once()

    async def test_invalid_dynamic_request_age_returns_400_without_dispatch(self) -> None:
        for header in (
            "max-age=invalid", "only-if-cached, max-age=invalid", "max-age",
            "max-age=", "max-age=-1", "max-age=1.5", 'max-age="60',
        ):
            with self.subTest(header=header), patch.object(
                td_webserver, "run_td_cli", new_callable=AsyncMock
            ) as data_runner, patch.object(
                td_webserver, "run_device_action_cli", new_callable=AsyncMock
            ) as action_runner:
                response = await self.client.get(
                    f"/api/data/{td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME}",
                    headers={"Cache-Control": header},
                )
                self.assertEqual(response.status, 400)
                self.assertIn(
                    "Invalid Cache-Control max-age: expected a non-negative integer",
                    await response.text(),
                )
                data_runner.assert_not_awaited()
                action_runner.assert_not_awaited()

    async def test_quoted_and_unquoted_request_ages_have_the_same_cache_policy(self) -> None:
        filename = td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME
        file_path = self.data_dir / filename

        async def refresh(*args, **kwargs):
            file_path.write_bytes(b"replacement")
            return 0

        for age, expected_calls, expected_body in (
            ("60", 0, b"old"), ("1", 1, b"replacement"),
        ):
            for value in (age, f'"{age}"'):
                with self.subTest(value=value):
                    file_path.write_bytes(b"old")
                    os.utime(file_path, (990, 990))
                    with patch.object(td_webserver.time, "time", return_value=1000), patch.object(
                        td_webserver, "run_td_cli", side_effect=refresh
                    ) as runner:
                        response = await self.client.get(
                            f"/api/data/{filename}",
                            headers={"Cache-Control": f"max-age={value}"},
                        )
                        self.assertEqual(response.status, 200)
                        self.assertEqual(await response.read(), expected_body)
                    self.assertEqual(runner.await_count, expected_calls)

    async def test_age_validation_preserves_static_checkpoint_and_404_paths(self) -> None:
        checkpoint = "td-otbr-cli-router-table.partial.json"
        (self.data_dir / checkpoint).write_bytes(b"checkpoint")
        cases = (
            ("Eve%20Thread%20Network%20Layout.evethreadlayout", "max-age=invalid", 200, self.data_content),
            (checkpoint, "max-age=invalid", 200, b"checkpoint"),
            ("unknown.json", "max-age=invalid", 404, None),
            (td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME, "only-if-cached, max-age=60", 404, None),
        )
        with patch.object(td_webserver, "run_td_cli", new_callable=AsyncMock) as runner:
            for filename, header, status, body in cases:
                with self.subTest(filename=filename):
                    response = await self.client.get(
                        f"/api/data/{filename}", headers={"Cache-Control": header}
                    )
                    self.assertEqual(response.status, status)
                    if body is not None:
                        self.assertEqual(await response.read(), body)
            runner.assert_not_awaited()

    async def test_secret_log_override_is_forwarded_only_to_rest_jobs(self) -> None:
        with patch.object(td_webserver.aiohttp.web, "run_app") as run_app:
            td_webserver.main([
                "--datadir", str(self.data_dir), "--port", "0",
                "--log-thread-secrets",
            ])
        app = run_app.call_args.args[0]
        client = TestClient(TestServer(app))
        await client.start_server()
        commands: list[list[str]] = []

        async def fake_td_cli(args, data_dir, *, timeout_s=None):
            commands.append(args)
            output_name = (
                td_webserver.OTBR_RESTAPI_DEVICES_LIST_FILENAME
                if args[0] == "otbr-restapi"
                else td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME
            )
            (data_dir / output_name).write_text("[]", encoding="utf-8")
            return 0

        try:
            with patch.object(td_webserver, "run_td_cli", side_effect=fake_td_cli):
                rest_response = await client.get(
                    f"/api/data/{td_webserver.OTBR_RESTAPI_DEVICES_LIST_FILENAME}"
                )
                cli_response = await client.get(
                    f"/api/data/{td_webserver.OTBR_CLI_ROUTER_TABLE_FILENAME}"
                )

            self.assertEqual(rest_response.status, 200)
            self.assertEqual(cli_response.status, 200)
            self.assertEqual(commands[0][:2], ["otbr-restapi", "--log-thread-secrets"])
            self.assertEqual(commands[1][0], "otbr-cli")
            self.assertNotIn("--debug", commands[0])
            self.assertNotIn("--debug", commands[1])
        finally:
            await client.close()

    async def test_logging_level_does_not_change_cache_or_collector_arguments(self) -> None:
        commands: list[list[str]] = []

        async def fake_td_cli(args, data_dir, *, timeout_s=None):
            commands.append(list(args))
            (data_dir / td_webserver.OTBR_RESTAPI_DEVICES_LIST_FILENAME).write_text(
                "[]", encoding="utf-8"
            )
            return 0

        path = f"/api/data/{td_webserver.OTBR_RESTAPI_DEVICES_LIST_FILENAME}"
        with patch.object(td_webserver, "run_td_cli", side_effect=fake_td_cli):
            with patch.dict(os.environ, {"TD_DEBUG_LEVEL": "INFO"}):
                first = await self.client.get(path, headers={"Cache-Control": "no-cache"})
            with patch.dict(os.environ, {"TD_DEBUG_LEVEL": "DEBUG"}):
                second = await self.client.get(path, headers={"Cache-Control": "no-cache"})
                cached = await self.client.get(path)

        self.assertEqual((first.status, second.status, cached.status), (200, 200, 200))
        self.assertEqual(len(commands), 2)
        self.assertEqual(commands[0], commands[1])
        self.assertNotIn("--debug", commands[0])