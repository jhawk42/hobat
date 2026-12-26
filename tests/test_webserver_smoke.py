"""Refactor smoke tests 

Exercises the three primary execution paths through handle_data_api so that
every subsequent refactor phase can be verified against them.

  Path A — STATIC file served: file exists on disk → 200 with its contents.
  Path B — Short-cost regen:   dynamic file missing, low action_cost_s → td_cli
                                 is called, file written, 200 returned.
  Path C — Long-cost 202:      dynamic file missing, force_async=True (or
                                 action_cost_s > threshold) → 202 + job_id
                                 returned immediately without blocking.

These tests must pass before and after every refactor phase.

Run with:
    PYTHONPATH=/workspaces/tdash/src python -m pytest tests/test_webserver_smoke.py -v
"""

from __future__ import annotations
import td_webserver

import asyncio
import json
import sys
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from webserver_test_support import (
    make_data_request as _make_request,
    make_webserver_app as _make_app,
    reset_webserver_state as _reset_module_state,
)

# ---------------------------------------------------------------------------
# Helpers (mirrors the pattern established in test_td_webserver_concurrency.py)
# ---------------------------------------------------------------------------

class SmokeTestBase(unittest.IsolatedAsyncioTestCase):
    """Common setUp / tearDown for all smoke tests."""

    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmpdir.name)
        _reset_module_state()

    def tearDown(self) -> None:
        _reset_module_state()
        self._tmpdir.cleanup()


class TestCatalogApi(SmokeTestBase):
    async def test_returns_startup_catalog_without_caching(self) -> None:
        from td_dataset_catalog import load_dataset_catalog

        catalog = load_dataset_catalog()
        request = MagicMock()
        request.app = {td_webserver.TD_CATALOG_APP_KEY: catalog}

        response = await td_webserver.handle_catalog_api(request)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(json.loads(response.body), catalog)

    async def test_catalog_responds_while_capability_inspection_is_blocked(self) -> None:
        from td_dataset_catalog import load_dataset_catalog
        from td_source_capabilities import SourceCapabilityService

        service = SourceCapabilityService(probes={})
        started = threading.Event()
        release = threading.Event()
        original = service._read_files

        def delayed(*args):
            started.set()
            if not release.wait(5):
                raise TimeoutError("Catalog was blocked behind capability inspection")
            return original(*args)

        request = MagicMock()
        request.app = {
            td_webserver.TD_CATALOG_APP_KEY: load_dataset_catalog(),
            td_webserver.TD_DATA_DIR_APP_KEY: self.data_dir,
            td_webserver.TD_SOURCE_CAPABILITIES_APP_KEY: service,
        }
        with patch.object(service, "_read_files", side_effect=delayed) as inspect:
            first = asyncio.create_task(td_webserver.handle_capabilities_api(request))
            second = asyncio.create_task(td_webserver.handle_capabilities_api(request))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 5))
                response = await asyncio.wait_for(td_webserver.handle_catalog_api(request), 0.5)
                self.assertEqual(response.status, 200)
                self.assertFalse(first.done())
                self.assertFalse(second.done())
            finally:
                release.set()
            responses = await asyncio.gather(first, second)
        self.assertEqual(inspect.call_count, 1)
        self.assertEqual(json.loads(responses[0].body)["files"], json.loads(responses[1].body)["files"])


# ---------------------------------------------------------------------------
# Path A — STATIC file served
# ---------------------------------------------------------------------------

class TestSmokePath_A_StaticFile(SmokeTestBase):
    """Path A: a STATIC file that exists on disk is served with 200."""

    async def test_static_file_returns_200_with_content(self) -> None:
        # "Eve Thread Network Layout.evethreadlayout" is STATIC in FILE_ACTION_MAP.
        filename = "Eve Thread Network Layout.evethreadlayout"
        content = b'{"devices": []}'
        (self.data_dir / filename).write_bytes(content)

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        response = await td_webserver.handle_data_api(req)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, content)

    async def test_static_file_missing_returns_404(self) -> None:
        """A STATIC file that is absent on disk must yield 404, not a regen attempt."""
        import aiohttp.web

        filename = "Eve Thread Network Layout.evethreadlayout"
        # Do NOT write the file — it should be absent.
        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        with self.assertRaises(aiohttp.web.HTTPNotFound):
            await td_webserver.handle_data_api(req)

    async def test_path_traversal_returns_404(self) -> None:
        """A filename containing path-traversal characters must yield 404."""
        import aiohttp.web

        app = _make_app(self.data_dir)
        req = _make_request("../etc/passwd", app)

        with self.assertRaises(aiohttp.web.HTTPNotFound):
            await td_webserver.handle_data_api(req)

    async def test_unknown_filename_returns_404(self) -> None:
        """A filename not in FILE_ACTION_MAP must yield 404."""
        import aiohttp.web

        app = _make_app(self.data_dir)
        req = _make_request("not-a-known-file.json", app)

        with self.assertRaises(aiohttp.web.HTTPNotFound):
            await td_webserver.handle_data_api(req)


# ---------------------------------------------------------------------------
# Path B — Short-cost regen
# ---------------------------------------------------------------------------

class TestSmokePath_B_ShortCostRegen(SmokeTestBase):
    """Path B: dynamic file absent/stale → td_cli called → 200 returned."""

    async def test_missing_file_triggers_regen_and_returns_200(self) -> None:
        # "td-otbr-cli-router-table.json" has action_cost_s=1 → short-cost path.
        filename = "td-otbr-cli-router-table.json"
        file_path = self.data_dir / filename
        content = b'{"routers": []}'

        async def fake_td_cli(args, data_dir, *, timeout_s=None):
            file_path.write_bytes(content)
            return 0

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        with patch.object(td_webserver, "run_td_cli", side_effect=fake_td_cli):
            response = await td_webserver.handle_data_api(req)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, content)

    async def test_cache_only_missing_file_returns_404_without_regeneration(self) -> None:
        """Cache Only must not create a missing dynamic snapshot."""
        import aiohttp.web

        for filename in (
            "td-otbr-cli-router-table.json",
            "td-otbr-cli-meshdiag-topology.json",
        ):
            with self.subTest(filename=filename):
                app = _make_app(self.data_dir)
                req = _make_request(
                    filename, app, cache_control="only-if-cached, max-age=31536000"
                )
                with (
                    patch.object(td_webserver, "run_td_cli", new_callable=AsyncMock) as run_cli,
                    patch.object(td_webserver, "_dispatch_short_cost", new_callable=AsyncMock) as short,
                    patch.object(td_webserver, "_dispatch_long_cost", new_callable=AsyncMock) as long,
                ):
                    with self.assertRaisesRegex(
                        aiohttp.web.HTTPNotFound, "Cache-only data file not available"
                    ):
                        await td_webserver.handle_data_api(req)

                run_cli.assert_not_awaited()
                short.assert_not_awaited()
                long.assert_not_awaited()
                self.assertFalse((self.data_dir / filename).exists())

    async def test_fresh_file_served_without_regen(self) -> None:
        """A fresh file on disk must be served without invoking run_td_cli."""
        filename = "td-otbr-cli-router-table.json"
        content = b'{"cached": true}'
        (self.data_dir / filename).write_bytes(content)

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        td_cli_called = False

        async def should_not_be_called(args, data_dir, *, timeout_s=None):
            nonlocal td_cli_called
            td_cli_called = True
            return 0

        with patch.object(td_webserver, "run_td_cli", side_effect=should_not_be_called):
            response = await td_webserver.handle_data_api(req)

        self.assertFalse(
            td_cli_called, "run_td_cli must not be called for a fresh file")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, content)

    async def test_no_cache_header_forces_regen(self) -> None:
        """Cache-Control: no-cache must force regen even when the file is fresh."""
        filename = "td-otbr-cli-router-table.json"
        old_content = b'{"old": true}'
        new_content = b'{"new": true}'
        (self.data_dir / filename).write_bytes(old_content)

        app = _make_app(self.data_dir)
        req = _make_request(filename, app, no_cache=True)

        async def overwrite_td_cli(args, data_dir, *, timeout_s=None):
            (data_dir / filename).write_bytes(new_content)
            return 0

        with patch.object(td_webserver, "run_td_cli", side_effect=overwrite_td_cli):
            response = await td_webserver.handle_data_api(req)

        self.assertEqual(response.status, 200)
        self.assertEqual(response.body, new_content)

    async def test_short_cost_td_cli_failure_returns_502(self) -> None:
        """A non-zero td_cli exit code on the short-cost path must yield HTTPBadGateway."""
        import aiohttp.web

        filename = "td-otbr-cli-router-table.json"

        async def failing_td_cli(args, data_dir, *, timeout_s=None):
            return 1  # non-zero exit

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        with patch.object(td_webserver, "run_td_cli", side_effect=failing_td_cli):
            with self.assertRaises(aiohttp.web.HTTPBadGateway):
                await td_webserver.handle_data_api(req)


# ---------------------------------------------------------------------------
# Path C — Long-cost 202
# ---------------------------------------------------------------------------

class TestSmokePath_C_LongCost202(SmokeTestBase):
    """Path C: force_async=True (or cost > threshold) → immediate 202 + job_id."""

    async def test_multicast_actions_refresh_independently(self) -> None:
        nodes, ftd = "multicast-nodes", "multicast-network"
        app = _make_app(self.data_dir)

        def filename(command):
            return f"td-otbr-cli-networkdiag-{command}.json"

        async def handle(command, cache_control=""):
            return await td_webserver.handle_data_api(
                _make_request(filename(command), app, cache_control=cache_control)
            )

        async def collect(args, data_dir, **_kwargs):
            (data_dir / filename(args[-1])).write_bytes(b"[]")
            return 0

        (self.data_dir / filename(ftd)).write_bytes(b"[]")
        (self.data_dir / filename(f"{nodes}.partial")).write_bytes(b"[]")
        cache_only = "only-if-cached, max-age=31536000"
        with patch.object(td_webserver, "run_td_cli", side_effect=collect) as run:
            with self.assertRaises(td_webserver.aiohttp.web.HTTPNotFound):
                await handle(nodes, cache_only)
            self.assertEqual((await handle(f"{nodes}.partial", cache_only)).status, 200)
            self.assertEqual((await handle(ftd)).status, 200)
            run.assert_not_awaited()

            started = await handle(nodes)
            self.assertEqual(started.status, 202)
            await asyncio.gather(*list(td_webserver._background_tasks))
            job = td_webserver._job_registry[json.loads(started.text)["job_id"]]
            self.assertEqual(job.status, td_webserver.JOB_STATUS_DONE)
            self.assertEqual((await handle(nodes, cache_only)).status, 200)
            self.assertEqual([call.args[0] for call in run.await_args_list], [
                ["otbr-cli", "networkdiag", nodes],
            ])

            run.reset_mock()
            self.assertEqual((await handle(nodes, "no-cache")).status, 202)
            self.assertEqual((await handle(ftd, "no-cache")).status, 202)
            await asyncio.gather(*list(td_webserver._background_tasks))
            self.assertCountEqual([call.args[0] for call in run.await_args_list], [
                ["otbr-cli", "networkdiag", nodes], ["otbr-cli", "networkdiag", ftd],
            ])

            run.side_effect = None
            run.return_value = 5
            failed = await handle(nodes, "no-cache")
            self.assertEqual(failed.status, 202)
            await asyncio.gather(*list(td_webserver._background_tasks))
            job = td_webserver._job_registry[json.loads(failed.text)["job_id"]]
            self.assertEqual(job.status, td_webserver.JOB_STATUS_ERROR)
            self.assertEqual(job.detail, "td_cli exit code 5")
            self.assertEqual((await handle(nodes, cache_only)).status, 200)

    async def test_meshdiag_topology_returns_202_with_full_outer_deadline(self) -> None:
        filename = "td-otbr-cli-meshdiag-topology.json"
        observed_timeouts = []

        async def mocked_td_cli(args, data_dir, *, timeout_s=None):
            observed_timeouts.append(timeout_s)
            (data_dir / filename).write_bytes(b"{}")
            return 0

        app = _make_app(self.data_dir)
        request = _make_request(filename, app)

        with patch.object(td_webserver, "run_td_cli", side_effect=mocked_td_cli):
            response = await td_webserver.handle_data_api(request)
            self.assertEqual(response.status, 202)
            await asyncio.gather(
                *list(td_webserver._background_tasks),
                return_exceptions=True,
            )

        self.assertEqual(observed_timeouts, [45.0])

    async def test_force_async_file_returns_202_immediately(self) -> None:
        # "td-otbr-cli-meshdiag-router-neighbortables.json" has force_async=True.
        filename = "td-otbr-cli-meshdiag-router-neighbortables.json"

        # td_cli will block on this event; the handler must still return 202 first.
        td_cli_started = asyncio.Event()
        td_cli_proceed = asyncio.Event()

        async def blocking_td_cli(args, data_dir, *, timeout_s=None):
            td_cli_started.set()
            await td_cli_proceed.wait()
            (data_dir / filename).write_bytes(b"{}")
            return 0

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        # The patch must stay active while the background task runs run_td_cli.
        with patch.object(td_webserver, "run_td_cli", side_effect=blocking_td_cli):
            response = await td_webserver.handle_data_api(req)

            self.assertEqual(response.status, 202)
            body = json.loads(response.text)
            self.assertIn("job_id", body)
            self.assertEqual(body["status"], "running")
            self.assertEqual(body["filename"], filename)

            # Unblock and drain background tasks while the mock is still active.
            td_cli_proceed.set()
            await asyncio.gather(*list(td_webserver._background_tasks), return_exceptions=True)

    async def test_long_cost_threshold_file_returns_202(self) -> None:
        """A file whose action_cost_s exceeds _LONG_COST_THRESHOLD_S returns 202."""
        # "td-otbr-cli-networkdiag-fetch-all.json" has action_cost_s=480 > 300.
        filename = "td-otbr-cli-networkdiag-fetch-all.json"

        proceed = asyncio.Event()

        async def blocking_td_cli(args, data_dir, *, timeout_s=None):
            await proceed.wait()
            (data_dir / filename).write_bytes(b"{}")
            return 0

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        # Keep patch active while the background task runs run_td_cli.
        with patch.object(td_webserver, "run_td_cli", side_effect=blocking_td_cli):
            response = await td_webserver.handle_data_api(req)

            self.assertEqual(response.status, 202)
            body = json.loads(response.text)
            self.assertIn("job_id", body)

            proceed.set()
            await asyncio.gather(*list(td_webserver._background_tasks), return_exceptions=True)

    async def test_duplicate_long_cost_request_reuses_job_id(self) -> None:
        """A second request for the same long-cost file while running gets the same job_id."""
        filename = "td-otbr-cli-networkdiag-fetch-all.json"

        proceed = asyncio.Event()

        async def blocking_td_cli(args, data_dir, *, timeout_s=None):
            await proceed.wait()
            (data_dir / filename).write_bytes(b"{}")
            return 0

        app = _make_app(self.data_dir)
        req = _make_request(filename, app)

        # Keep patch active while the background task runs run_td_cli.
        with patch.object(td_webserver, "run_td_cli", side_effect=blocking_td_cli):
            resp1 = await td_webserver.handle_data_api(req)
            resp2 = await td_webserver.handle_data_api(req)

            body1 = json.loads(resp1.text)
            body2 = json.loads(resp2.text)
            self.assertEqual(resp1.status, 202)
            self.assertEqual(resp2.status, 202)
            self.assertEqual(
                body1["job_id"], body2["job_id"],
                "Duplicate in-flight requests must reuse the same job_id",
            )

            proceed.set()
            await asyncio.gather(*list(td_webserver._background_tasks), return_exceptions=True)


if __name__ == "__main__":
    unittest.main()
