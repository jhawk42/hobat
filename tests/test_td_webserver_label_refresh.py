"""The dashboard loads the label map through /api/data, which also maintains it."""

import asyncio
import json
import os
import time
from unittest.mock import AsyncMock, patch

import aiohttp.web
import pytest
from aiohttp.test_utils import TestClient, TestServer

import td_webserver
from td_const import (
    EXTADDR_DEVICE_LABEL_MAP_FILENAME, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME, OTBR_CLI_THREAD_NETWORK_INFO_FILENAME,
)
from td_scheduler import Scheduler, SchedulerSettings

URL = f"/api/data/{EXTADDR_DEVICE_LABEL_MAP_FILENAME}"
SAVED = [{"extAddress": "1" * 16, "deviceLabel": "Kitchen"}]
CACHE_ONLY = {"Cache-Control": "only-if-cached, max-age=999999999"}
REFRESH = {"Cache-Control": "no-cache"}


@pytest.fixture(autouse=True)
def clean_server(monkeypatch):
    monkeypatch.delenv("TD_EXT_PAN_ID", raising=False)
    td_webserver._source_locks.clear()
    td_webserver._active_processes.clear()
    yield
    td_webserver._source_locks.clear()


def _data(directory, *, saved=True, network=True):
    path = directory / EXTADDR_DEVICE_LABEL_MAP_FILENAME
    if saved:
        path.write_text(json.dumps(SAVED))
        stale = time.time() - 30 * 86400
        os.utime(path, (stale, stale))
    if network:
        (directory / OTBR_CLI_THREAD_NETWORK_INFO_FILENAME).write_text('{"extPanId": "1234567890abcdef"}')
    (directory / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME).write_text(json.dumps([{"extAddress": "2" * 16}]))
    return path


async def _get(directory, *headers, mode="apply"):
    app = aiohttp.web.Application()
    app[td_webserver.TD_DATA_DIR_APP_KEY] = directory
    app[td_webserver.TD_SCHEDULER_APP_KEY] = Scheduler(directory, SchedulerSettings(device_label_mode=mode))
    app.router.add_get("/api/data/{filename}", td_webserver.handle_data_api)
    results = []
    async with TestClient(TestServer(app)) as client:
        for item in headers:
            response = await client.get(URL, headers=item)
            results.append((response.status, await response.json() if response.status == 200 else None))
    return results


@pytest.mark.parametrize("saved", [True, False])
def test_load_adds_devices_from_cached_files(tmp_path, saved):
    path = _data(tmp_path, saved=saved)
    (status, rows), = asyncio.run(_get(tmp_path, {}))
    assert status == 200 and rows == json.loads(path.read_bytes())
    assert [row["extAddress"] for row in rows] == ["1" * 16] * saved + ["2" * 16]


@pytest.mark.parametrize("mode,headers", [("apply", CACHE_ONLY), ("report", {}), ("off", {}), ("off", REFRESH)])
def test_cache_only_and_disabled_modes_never_run_maintenance(tmp_path, mode, headers):
    path = _data(tmp_path)
    before = path.read_bytes()
    with patch.object(td_webserver, "run_td_cli", AsyncMock()) as run:
        assert asyncio.run(_get(tmp_path, headers, mode=mode)) == [(200, SAVED)]
    run.assert_not_called()
    assert path.read_bytes() == before


@pytest.mark.parametrize("failure", [{"return_value": 2}, {"side_effect": TimeoutError()}])
def test_failed_update_serves_saved_labels_but_explicit_refresh_reports_it(tmp_path, failure):
    _data(tmp_path)
    with patch.object(td_webserver, "run_td_cli", AsyncMock(**failure)):
        ordinary, explicit = asyncio.run(_get(tmp_path, {}, REFRESH))
    assert ordinary == (200, SAVED)
    assert explicit[0] >= 500


def test_failed_update_without_a_saved_map_is_an_error(tmp_path):
    _data(tmp_path, saved=False, network=False)
    (status, _), = asyncio.run(_get(tmp_path, {}))
    assert status == 502


def test_nothing_to_add_without_a_saved_map_is_not_found(tmp_path):
    _data(tmp_path, saved=False)
    (tmp_path / OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME).unlink()
    (status, _), = asyncio.run(_get(tmp_path, {}))
    assert status == 404


def test_refresh_shares_the_lock_used_by_label_saves(tmp_path):
    _data(tmp_path)

    async def exercise():
        lock = td_webserver._get_source_lock("device-label")
        with patch.object(td_webserver, "run_td_cli", AsyncMock(return_value=0)) as run:
            async with lock:
                load = asyncio.create_task(_get(tmp_path, {}))
                await asyncio.sleep(0.3)
                run.assert_not_called()
            await load
            run.assert_called_once()

    asyncio.run(exercise())
