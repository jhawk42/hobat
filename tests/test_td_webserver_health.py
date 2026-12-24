"""Health API handler tests."""

from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp.web
from aiohttp.test_utils import TestClient, TestServer

import td_webserver
from td_health_observation_store import HOBAT_DATABASE_FILENAME
from td_health_sqlite import SQLiteHealthStore
from test_td_health_sqlite import _result, expect_device
from webserver_test_support import cleanup_webserver_state, reset_webserver_state, run_job_cleanup_sweep


def _request(data_dir, *, query=None, match_info=None):
    request = MagicMock()
    request.app = {td_webserver.TD_DATA_DIR_APP_KEY: data_dir}
    request.query = query or {}
    request.match_info = match_info or {}
    return request


def _patch_request(data_dir, *, network, device_id, payload):
    request = _request(
        data_dir, query={"network": network},
        match_info={"device_id": device_id},
    )
    request.content_type = "application/json"
    request.content_length = None
    request.content = MagicMock()
    request.content.iter_chunked = _chunked_content(json.dumps(payload).encode("utf-8"))
    return request


def _chunked_content(*chunks):
    async def iterate_chunks(_size):
        for chunk in chunks:
            yield chunk

    return iterate_chunks


class HealthApiTests(unittest.IsolatedAsyncioTestCase):
    async def test_roster_get_never_initializes_a_missing_store(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            with self.assertRaises(aiohttp.web.HTTPServiceUnavailable):
                await td_webserver.handle_health_roster_api(_request(
                    data_dir, query={"network": "extpan:78b9775b001c1cbe"},
                ))
            self.assertFalse((data_dir / HOBAT_DATABASE_FILENAME).exists())

    async def test_roster_patch_rejects_invalid_content_and_boolean_revision(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            SQLiteHealthStore(data_dir / HOBAT_DATABASE_FILENAME)
            network = "extpan:78b9775b001c1cbe"
            device_id = "extaddr:8672766ae0578187"
            payload = {
                "action": "retire",
                "requestId": "63b4c344-c7f9-41ce-9f3e-a62d4eb7b116",
                "expectedRevision": True,
            }
            request = _patch_request(
                data_dir, network=network, device_id=device_id, payload=payload,
            )
            with self.assertRaises(aiohttp.web.HTTPBadRequest):
                await td_webserver.handle_health_roster_device_patch_api(request)
            request.content_type = "text/plain"
            with self.assertRaises(aiohttp.web.HTTPUnsupportedMediaType):
                await td_webserver.handle_health_roster_device_patch_api(request)
            request.content_type = "application/json"
            request.content.iter_chunked = _chunked_content(b"x" * 8_192, b"x" * 8_193)
            with self.assertRaises(aiohttp.web.HTTPRequestEntityTooLarge):
                await td_webserver.handle_health_roster_device_patch_api(request)

    async def test_roster_patch_reads_valid_json_split_across_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            data_dir = Path(directory)
            network = "extpan:78b9775b001c1cbe"
            device_id = "extaddr:8672766ae0578187"
            store = SQLiteHealthStore(data_dir / HOBAT_DATABASE_FILENAME)
            expect_device(store, network, device_id, "Router")
            payload = json.dumps({
                "action": "mark-offline",
                "requestId": "63b4c344-c7f9-41ce-9f3e-a62d4eb7b116",
                "expectedRevision": 1,
            }).encode("utf-8")
            request = _patch_request(
                data_dir, network=network, device_id=device_id, payload={},
            )
            split = len(payload) // 2
            request.content.iter_chunked = _chunked_content(payload[:split], payload[split:])

            response = await td_webserver.handle_health_roster_device_patch_api(request)

            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.text)["rosterState"], "intentionally-offline")


class HealthJobLifecycleTests(unittest.IsolatedAsyncioTestCase):
    dataset = td_webserver._HEALTH_CHECK_JOB

    def setUp(self) -> None:
        reset_webserver_state()
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.addAsyncCleanup(cleanup_webserver_state)
        self.data_dir = Path(self._tmpdir.name)

    def _process_request(self):
        request = _request(self.data_dir)
        request.content_type = "application/json"
        request.json = AsyncMock(return_value={})
        return request

    async def test_prestart_health_cancel_finalizes_status_and_releases_index(self) -> None:
        completed = asyncio.Event()
        with patch.object(td_webserver, "run_device_action_cli", new_callable=AsyncMock) as runner:
            response = await td_webserver.handle_health_process_api(self._process_request())
            job_id = json.loads(response.text)["job_id"]
            task = td_webserver._job_runtime_registry[job_id].task
            task.add_done_callback(lambda _: completed.set())
            cancelled = await td_webserver.handle_job_cancel_api(
                _request(self.data_dir, match_info={"job_id": job_id}),
            )
            self.assertEqual(cancelled.status, 202)
            await asyncio.gather(task, return_exceptions=True)
            await asyncio.wait_for(completed.wait(), timeout=1)
            poll = await td_webserver.handle_job_api(
                _request(self.data_dir, match_info={"job_id": job_id}),
            )
            self.assertEqual(json.loads(poll.text), {
                "status": "cancelled", "detail": td_webserver._JOB_CANCEL_GRACE_DETAIL,
                "task": "health-process", "dataset": self.dataset,
            })
            self.assertEqual(poll.headers["Cache-Control"], "no-store")
            self.assertNotIn(self.dataset, td_webserver._health_job_id_by_dataset)
            self.assertNotIn(job_id, td_webserver._job_runtime_registry)
            self.assertNotIn(task, td_webserver._job_id_by_task)
            self.assertNotIn(task, td_webserver._background_tasks)
            self.assertEqual(td_webserver._project_pending_jobs(), [])
            next_response = await td_webserver.handle_health_process_api(self._process_request())
            next_id = json.loads(next_response.text)["job_id"]
            self.assertNotEqual(next_id, job_id)
            self.assertEqual(td_webserver._health_job_id_by_dataset[self.dataset], next_id)
            next_task = td_webserver._job_runtime_registry[next_id].task
            td_webserver._cancel_generic_job(next_id)
            await asyncio.gather(next_task, return_exceptions=True)
            runner.assert_not_awaited()

    async def test_expired_health_job_cleanup_preserves_active_request_deduplication(self) -> None:
        td_webserver._job_registry["old"] = td_webserver.JobStatus(
            job_id="old", filename="", status="done", dataset=self.dataset, created_at=0,
        )
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args, **kwargs):
            started.set()
            await release.wait()
            return 0, b'{"checkId":"observation:1","created":false}', b"", 0.1

        with patch.object(td_webserver.time, "time", return_value=1000), patch.object(
            td_webserver, "run_device_action_cli", side_effect=run
        ) as runner:
            response = await td_webserver.handle_health_process_api(self._process_request())
            job_id = json.loads(response.text)["job_id"]
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                await run_job_cleanup_sweep()
                self.assertNotIn("old", td_webserver._job_registry)
                self.assertIn(job_id, td_webserver._job_runtime_registry)
                self.assertEqual(td_webserver._health_job_id_by_dataset[self.dataset], job_id)
                duplicate = await td_webserver.handle_health_process_api(self._process_request())
                self.assertEqual(json.loads(duplicate.text)["job_id"], job_id)
                self.assertEqual(duplicate.status, 202)
                self.assertEqual(duplicate.headers["Location"], response.headers["Location"])
                self.assertEqual(duplicate.headers["Cache-Control"], "no-store")
                self.assertEqual(len(td_webserver._job_registry), 1)
                runner.assert_awaited_once()
            finally:
                release.set()
                await asyncio.gather(*list(td_webserver._background_tasks), return_exceptions=True)

    async def test_cleanup_releases_only_expired_jobs_owned_dataset_index(self) -> None:
        for indexed in (True, False):
            with self.subTest(indexed=indexed):
                td_webserver._job_registry["old"] = td_webserver.JobStatus(
                    job_id="old", filename="", status="done", dataset=self.dataset, created_at=0,
                )
                td_webserver._health_job_id_by_dataset["other-dataset"] = "other-job"
                if indexed:
                    td_webserver._health_job_id_by_dataset[self.dataset] = "old"
                with patch.object(td_webserver.time, "time", return_value=1000):
                    await run_job_cleanup_sweep()
                self.assertNotIn("old", td_webserver._job_registry)
                self.assertEqual(
                    td_webserver._health_job_id_by_dataset, {"other-dataset": "other-job"},
                )

    async def test_older_health_worker_finally_preserves_newer_dataset_index(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def run(*args, **kwargs):
            started.set()
            await release.wait()
            return 0, b'{"checkId":"observation:1","created":false}', b"", 0.1

        with patch.object(td_webserver, "run_device_action_cli", side_effect=run):
            response = await td_webserver.handle_health_process_api(self._process_request())
            job_id = json.loads(response.text)["job_id"]
            task = td_webserver._job_runtime_registry[job_id].task
            try:
                await asyncio.wait_for(started.wait(), timeout=1)
                td_webserver._health_job_id_by_dataset[self.dataset] = "newer"
                td_webserver._health_job_id_by_dataset["other-dataset"] = "other-job"
                release.set()
                await asyncio.wait_for(task, timeout=1)
                self.assertEqual(td_webserver._health_job_id_by_dataset, {
                    self.dataset: "newer", "other-dataset": "other-job",
                })
                self.assertEqual(td_webserver._job_registry[job_id].status, "done")
            finally:
                release.set()
                await asyncio.gather(task, return_exceptions=True)


class SameOriginApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.addAsyncCleanup(cleanup_webserver_state)
        self.data_dir = Path(self._tmpdir.name)
        SQLiteHealthStore(self.data_dir / HOBAT_DATABASE_FILENAME).save_check(*_result())
        with patch.object(td_webserver.aiohttp.web, "run_app") as run_app:
            td_webserver.main(["--datadir", str(self.data_dir), "--port", "0"])
        self.client = TestClient(TestServer(run_app.call_args.args[0]))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def test_same_origin_health_reads_reach_every_endpoint_without_cors(self) -> None:
        paths = (
            "/api/health", "/api/health/changes", "/api/health/checks", "/api/health/capabilities",
            "/api/health/devices/extaddr:8672766ae0578187",
            "/api/health/roster?network=extpan:78b9775b001c1cbe",
        )
        for path in paths:
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status, 200)
                self.assertFalse(
                    any(name.lower().startswith("access-control-") for name in response.headers)
                )

    async def test_foreign_origin_is_not_authorized_and_mutating_preflights_fail(self) -> None:
        health_paths = (
            "/api/health", "/api/health/changes", "/api/health/checks", "/api/health/capabilities",
            "/api/health/devices/extaddr:8672766ae0578187",
            "/api/health/roster?network=extpan:78b9775b001c1cbe",
        )
        for path in health_paths:
            with self.subTest(path=path):
                response = await self.client.get(
                    path, headers={"Origin": "https://foreign.example"}
                )
                self.assertEqual(response.status, 200)
                self.assertFalse(
                    any(name.lower().startswith("access-control-") for name in response.headers)
                )

        preflights = (
            ("/api/device/8672766ae0578187", "PATCH"),
            ("/api/job/job-1", "DELETE"),
        )
        for path, method in preflights:
            with self.subTest(path=path, method=method):
                response = await self.client.options(
                    path,
                    headers={
                        "Origin": "https://foreign.example",
                        "Access-Control-Request-Method": method,
                        "Access-Control-Request-Headers": "content-type",
                    },
                )
                self.assertEqual(response.status, 405)
                self.assertFalse(
                    any(name.lower().startswith("access-control-") for name in response.headers)
                )


class NetworkHealthApiTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from test_td_health_result import NETWORK, ROUTERS, Network, device

        self._tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmpdir.cleanup)
        self.addAsyncCleanup(cleanup_webserver_state)
        self.data_dir = Path(self._tmpdir.name)
        self.network, self.device = NETWORK, device
        self.facts = Network(self.data_dir / HOBAT_DATABASE_FILENAME)
        self.facts.expect(*range(10))
        self.first = self.facts.night(0, range(10), prefix="observation:")
        self.facts.night(1, range(9), prefix="observation:")
        self.newest = self.facts.night(2, (*range(9), 12), prefix="observation:")
        with patch.object(td_webserver.aiohttp.web, "run_app") as run_app:
            td_webserver.main(["--datadir", str(self.data_dir), "--port", "0"])
        self.client = TestClient(TestServer(run_app.call_args.args[0]))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    async def get(self, path, status=200):
        response = await self.client.get(path)
        self.assertEqual(response.status, status, path)
        self.assertEqual(any(
            name.lower().startswith("access-control-") for name in response.headers), False)
        if status == 200:
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            return await response.json()
        return response.reason

    def dump(self):
        with closing(sqlite3.connect(self.facts.path)) as connection:
            return tuple(connection.iterdump())

    async def test_reads_answer_for_the_network_and_never_write(self) -> None:
        before = self.dump()
        result = await self.get(f"/api/health?network={self.network}")
        self.assertEqual(result["check"]["checkId"], self.newest)
        self.assertEqual([item["rule"] for item in result["items"]], ["offline"])
        # The only network with checks is used when none is given.
        self.assertEqual((await self.get("/api/health"))["networkId"], self.network)
        past = await self.get(f"/api/health?check={self.first}")
        self.assertEqual((past["rating"], past["check"]["checkId"]), ("good", self.first))
        checks = await self.get("/api/health/checks")
        self.assertEqual([item["checkId"] for item in checks["checks"]][::2], [self.newest, self.first])
        changes = await self.get(f"/api/health/changes?check={self.newest}")
        self.assertEqual([item["deviceId"] for item in changes["changes"]["appeared"]], [self.device(12)])
        detail = await self.get(f"/api/health/devices/{self.device(9)}?check={self.newest}")
        self.assertEqual([item["rule"] for item in detail["items"]], ["offline"])
        roster = await self.get(
            f"/api/health/roster?network={self.network}&check={self.newest}&presence=offline")
        self.assertEqual([item["deviceId"] for item in roster["devices"]], [self.device(9)])
        self.assertEqual((roster["checkId"], roster["total"]), (self.newest, 11))
        self.assertEqual((await self.get("/api/health/capabilities"))["networkResult"], 1)
        self.assertEqual(self.dump(), before)

    async def test_reads_reject_unknown_checks_and_networks(self) -> None:
        await self.get("/api/health?check=assessment:1", 400)
        await self.get("/api/health?network=home", 400)
        for path in ("/api/health", "/api/health/changes", f"/api/health/devices/{self.device(1)}"):
            await self.get(f"{path}?check=observation:missing", 404)
        await self.get(f"/api/health/roster?network={self.network}&check=observation:missing", 404)
        await self.get(f"/api/health/devices/{self.device(40)}", 404)

    async def patch_roster(self, number, action, revision, **extra):
        response = await self.client.patch(
            f"/api/health/roster/{self.device(number)}?network={self.network}",
            json={"action": action, "expectedRevision": revision, **extra},
        )
        return response.status, await response.json() if response.status < 300 else response.reason

    async def test_roster_change_shows_on_the_next_read(self) -> None:
        status, _ = await self.patch_roster(
            9, "retire", 0, requestId="63b4c344-c7f9-41ce-9f3e-a62d4eb7b116",
            contextCheckId=self.newest,
        )
        self.assertEqual(status, 200)
        self.assertEqual((await self.get("/api/health"))["items"], [])

    async def test_enrolling_from_a_check_needs_the_device_in_it(self) -> None:
        request = dict(requestId="73b4c344-c7f9-41ce-9f3e-a62d4eb7b116", contextCheckId=self.newest)
        detail = await self.get(
            f"/api/health/roster/{self.device(12)}?network={self.network}&check={self.newest}")
        self.assertEqual((detail["allowedActions"], detail["contextCheckId"]), (["enroll"], self.newest))
        first = await self.patch_roster(12, "enroll", 0, **request)
        self.assertEqual(first[0], 201)
        self.assertEqual((await self.patch_roster(12, "enroll", 0, **request))[1], first[1])
        absent = await self.patch_roster(12, "enroll", 0, **{**request, "contextCheckId": self.first})
        self.assertEqual(absent, (409, "request-id-reused"))
        with closing(sqlite3.connect(self.facts.path)) as connection:
            self.assertEqual(connection.execute(
                "SELECT context_assessment_id, context_observation_id FROM roster_lifecycle_events"
            ).fetchall(), [(None, self.newest)])
            connection.execute("DELETE FROM expected_devices WHERE device_id=?", (self.device(12),))
            connection.commit()
        status, reason = await self.patch_roster(
            12, "enroll", 0, requestId="83b4c344-c7f9-41ce-9f3e-a62d4eb7b116", contextCheckId=self.first,
        )
        self.assertEqual((status, reason), (404, "device-not-found-in-network-context"))

    async def test_roster_action_follows_the_revision_and_the_current_state(self) -> None:
        ids = (f"{digit}3b4c344-c7f9-41ce-9f3e-a62d4eb7b116" for digit in "12345")
        status, offline = await self.patch_roster(1, "mark-offline", 0, requestId=next(ids), reason=" Away ")
        self.assertEqual((status, offline["rosterState"], offline["reason"]), (200, "intentionally-offline", "Away"))
        status, reason = await self.patch_roster(1, "retire", 0, requestId=next(ids))
        self.assertEqual((status, reason.split(":")[0]), (409, "stale-revision"))
        self.assertEqual(await self.patch_roster(1, "unretire", 1, requestId=next(ids)), (409, "invalid-transition"))
        status, same = await self.patch_roster(1, "mark-offline", 1, requestId=next(ids))
        self.assertEqual((status, same["changed"], same["eventId"]), (200, False, None))
        self.assertEqual((await self.patch_roster(1, "retire", 1, requestId=next(ids), contextAssessmentId="x"))[0], 400)
        detail = await self.get(f"/api/health/roster/{self.device(1)}?network={self.network}")
        self.assertEqual((detail["revision"], detail["allowedActions"]), (1, ["clear-offline", "retire"]))

    async def test_failed_roster_action_changes_nothing(self) -> None:
        before = self.dump()
        with patch("td_health_roster_mutation.json.dumps", side_effect=sqlite3.DatabaseError("injected")):
            status, _ = await self.patch_roster(
                1, "retire", 0, requestId="63b4c344-c7f9-41ce-9f3e-a62d4eb7b116")
        self.assertEqual(status, 500)
        self.assertEqual(self.dump(), before)

    async def test_receipt_saved_before_the_upgrade_still_answers_a_retry(self) -> None:
        """The digest covers the request as older versions wrote it."""
        payload = {
            "action": "enroll", "contextAssessmentId": None, "contextCheckId": self.newest,
            "deviceId": self.device(12), "deviceLabel": None, "expectedRevision": 0,
            "networkId": self.network, "reason": None,
        }
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        request_id = "73b4c344-c7f9-41ce-9f3e-a62d4eb7b116"
        with closing(sqlite3.connect(self.facts.path)) as connection, connection:
            connection.execute(
                """INSERT INTO roster_mutation_receipts(network_id, request_id, device_id, request_digest,
                   result_revision, response_json, committed_at) VALUES (?, ?, ?, ?, 1, ?, 'then')""",
                (self.network, request_id, self.device(12), digest, '{"changed": true, "stored": 1}'))
        self.assertEqual(
            await self.patch_roster(12, "enroll", 0, requestId=request_id, contextCheckId=self.newest),
            (201, {"changed": True, "stored": 1}))

    async def test_roster_action_reports_an_upgrade_that_cannot_run(self) -> None:
        from test_td_health_migrations import _create_schema_fixture

        self.facts.path.unlink()
        _create_schema_fixture(self.facts.path, 12)
        before = self.dump()
        full = shutil.disk_usage(self.data_dir)._replace(free=0)
        with patch("td_health_schema.shutil.disk_usage", return_value=full):
            status, reason = await self.patch_roster(
                1, "retire", 0, requestId="63b4c344-c7f9-41ce-9f3e-a62d4eb7b116")
        self.assertEqual(status, 503)
        self.assertIn("free disk space", reason)
        self.assertEqual(self.dump(), before)

    async def test_roster_page_rejects_unknown_filters(self) -> None:
        base = f"/api/health/roster?network={self.network}&check={self.newest}"
        for query in ("presence=healthy", "rosterState=online", "sort=unknown", "direction=sideways",
                      f"q={'x' * 121}", "limit=101"):
            with self.subTest(query=query):
                await self.get(f"{base}&{query}", 400)

    async def test_process_starts_one_job_and_takes_no_options(self) -> None:
        release = asyncio.Event()

        async def run(*args, **kwargs):
            await release.wait()
            return 0, b'{"checkId": "observation:new", "created": true, "networkId": "n"}', b"", 0.1

        self.assertEqual((await self.client.post("/api/health/process", data="{}")).status, 415)
        self.assertEqual((await self.client.post("/api/health/process", json={"dataset": "x"})).status, 400)
        with patch.object(td_webserver, "run_device_action_cli", side_effect=run) as runner:
            first = await self.client.post("/api/health/process", json={})
            again = await self.client.post("/api/health/process", json={})
            job = await first.json()
            self.assertEqual((first.status, (await again.json())["job_id"]), (202, job["job_id"]))
            release.set()
            await td_webserver._job_runtime_registry[job["job_id"]].task
        self.assertEqual(runner.await_args.args[0], ["health", "process", "--json"])
        self.assertEqual(td_webserver._job_registry[job["job_id"]].result, {
            "checkId": "observation:new", "created": True,
        })
