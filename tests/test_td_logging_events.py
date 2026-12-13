from __future__ import annotations

import json
import logging
import asyncio
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
from unittest.mock import AsyncMock, MagicMock

import pytest

import td_logging
from td_logging import (
    CLI_LOG_NAME, format_event, log_event, redact_command_args,
    redact_sensitive_text, routine_file_logging,
)


def test_file_log_appends_from_multiple_processes_and_reopens_after_rename(tmp_path):
    script = """
import logging, sys
from pathlib import Path
from td_logging import CLI_LOG_NAME, routine_file_logging
with routine_file_logging(Path(sys.argv[1]), CLI_LOG_NAME):
    for i in range(100):
        logging.warning("record %s:%d %s", sys.argv[2], i, "z" * 1000)
    print("ready", flush=True)
    if sys.argv[2] == "held":
        input()
        logging.warning("after rename")
"""
    env = {**os.environ, "PYTHONPATH": str(Path(td_logging.__file__).parent)}
    command = [sys.executable, "-c", script, str(tmp_path)]
    path = tmp_path / CLI_LOG_NAME
    held = subprocess.Popen(
        [*command, "held"], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    )
    with held:
        try:
            peers = [
                subprocess.Popen([*command, str(i)], env=env, stdout=subprocess.PIPE)
                for i in range(3)
            ]
            for peer in peers:
                assert peer.communicate(timeout=10)[0] == b"ready\n"
                assert peer.returncode == 0
            assert held.stdout.readline() == b"ready\n"
            lines = path.read_text().splitlines()
            assert len(lines) == 400
            assert {line.split(": record ")[1] for line in lines} == {
                f"{worker}:{i} {'z' * 1000}"
                for worker in ("held", "0", "1", "2") for i in range(100)
            }
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
            rotated = path.rename(tmp_path / "external")
            subprocess.run([*command, "fresh"], env=env, check=True, timeout=10)
            held.communicate(b"\n", timeout=10)
            assert held.returncode == 0
            assert len(rotated.read_text().splitlines()) == 400
            assert len(path.read_text().splitlines()) == 101
            assert "after rename" in path.read_text()
        finally:
            if held.poll() is None:
                held.kill()


def test_file_records_are_bounded_redacted_and_not_mutated(tmp_path, caplog):
    path = tmp_path / CLI_LOG_NAME
    with routine_file_logging(tmp_path, CLI_LOG_NAME):
        logging.warning("OPAQUE", extra={"td_file_omit": True})
        try:
            raise ValueError("password=SECRET")
        except ValueError:
            logging.exception(
                "GET /path?arbitrary=SECRET HTTP\nAuthorization: Bearer SECRET"
            )
        logging.warning("%s", "\u2603" * 24_000)

    lines = path.read_bytes().splitlines(keepends=True)
    assert len(lines[-1]) <= 64 * 1024
    assert lines[-1].decode("utf-8").endswith(" bytes]\n")
    assert b"SECRET" not in b"".join(lines)
    assert b"OPAQUE" not in b"".join(lines)
    assert "OPAQUE" in caplog.text and "Bearer SECRET" in caplog.text
    assert "ValueError: password=SECRET" in caplog.text


def test_file_rollover_keeps_one_generation(tmp_path):
    path = tmp_path / CLI_LOG_NAME
    first = tmp_path / f"{CLI_LOG_NAME}.1"
    first.write_text("displaced")
    with path.open("wb") as stream:
        stream.write(b"retained")
        stream.truncate(20 * 1024 * 1024 - 1)
    with routine_file_logging(tmp_path, CLI_LOG_NAME):
        logging.warning("cross the limit")
        logging.warning("new generation")
    assert first.stat().st_size < 20 * 1024 * 1024 + 64 * 1024
    with first.open("rb") as stream:
        assert stream.read(8) == b"retained"
    assert "new generation" in path.read_text()
    assert "cross the limit" not in path.read_text()
    assert set(tmp_path.iterdir()) == {path, first}


@pytest.mark.parametrize("failure", ["missing", "denied", "symlink", "fifo", "write"])
def test_file_failures_report_once_and_never_follow_or_create_dirs(
    tmp_path, monkeypatch, capsys, failure,
):
    folder = tmp_path / "logs"
    path = folder / CLI_LOG_NAME
    protected = tmp_path / "protected"
    protected.write_text("untouched")
    if failure != "missing":
        folder.mkdir()
    if failure == "symlink":
        path.symlink_to(protected)
    elif failure == "fifo":
        os.mkfifo(path)
    elif failure == "denied":
        def open_denied(*args):
            raise PermissionError(13, "Permission denied")
        monkeypatch.setattr(td_logging.os, "open", open_denied)
    elif failure == "write":
        def write_failed(*args):
            raise OSError(28, "No space left")
        monkeypatch.setattr(td_logging.os, "write", write_failed)

    with routine_file_logging(folder, CLI_LOG_NAME):
        logging.warning("failed record")
        logging.warning("another failed record")
        if failure == "missing":
            assert not folder.exists()
            folder.mkdir()
            logging.warning("recovered record")
            assert "recovered record" in path.read_text()
    assert protected.read_text() == "untouched"
    assert capsys.readouterr().err.count("record not written") == 1


def test_server_queue_drops_newest_without_blocking_event_loop(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(td_logging, "_FILE_QUEUE_SIZE", 2)
    listener_started = threading.Event()
    release = threading.Event()
    emit = td_logging._AppendLog.emit

    def hold_first(self, record):
        if record.msg == "held":
            listener_started.set()
            assert release.wait(5)
        emit(self, record)

    monkeypatch.setattr(td_logging._AppendLog, "emit", hold_first)

    async def drive_queue():
        logging.warning("held")
        assert await asyncio.to_thread(listener_started.wait, 2)
        logging.warning("queued first")
        logging.warning("queued second")
        logging.warning("not persisted")
        await asyncio.sleep(0)
        assert not release.is_set()

    with routine_file_logging(tmp_path, CLI_LOG_NAME, queued=True):
        try:
            asyncio.run(drive_queue())
        finally:
            release.set()
    text = (tmp_path / CLI_LOG_NAME).read_text()
    assert "queued first" in text and "queued second" in text
    assert "not persisted" not in text
    assert "1 file records dropped" in text
    assert "1 file records dropped" in capsys.readouterr().err


def test_server_queue_cuts_off_flush_and_reports_discarded_records(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(td_logging, "_FILE_SHUTDOWN_SECONDS", 0.05)
    started = threading.Event()
    release = threading.Event()
    done = threading.Event()
    emit = td_logging._AppendLog.emit
    close = td_logging._AppendLog.close

    def hold(self, record):
        started.set()
        release.wait(5)
        emit(self, record)

    def close_writer(self):
        was_open = self.fd is not None
        close(self)
        if was_open:
            done.set()

    monkeypatch.setattr(td_logging._AppendLog, "emit", hold)
    monkeypatch.setattr(td_logging._AppendLog, "close", close_writer)
    try:
        with routine_file_logging(tmp_path, CLI_LOG_NAME, queued=True):
            logging.warning("in flight")
            assert started.wait(2)
            logging.warning("must be discarded")
        assert "1 queued records discarded" in capsys.readouterr().err
    finally:
        release.set()
        assert done.wait(2)
    text = (tmp_path / CLI_LOG_NAME).read_text()
    assert "in flight" in text and "must be discarded" not in text


@pytest.mark.parametrize(
    "args,expected",
    [
        (["source-probe", "--json", "--source", "otbr-cli"],
         ["source-probe", "--json", "--source", "otbr-cli"]),
        (["health", "--json", "", "two words", "--json"],
         ["health", "--json", "", "two words", "--json"]),
        (["otbr-cli", "device", "ping", "--json", "--address", "::1"],
         ["otbr-cli", "device", "ping", "--json", "--address", "::1"]),
        (["otbr-restapi", "node", "dataset", "active", "get", "--text", "--raw"],
         ["otbr-restapi", "node", "dataset", "active", "get", "--text", "--raw"]),
        (["otbr-restapi", "node", "dataset", "active", "set", "--json", "SENTINEL"],
         ["otbr-restapi", "node", "dataset", "active", "set", "--json", "[Redacted input]"]),
        (["--json=SENTINEL", "--text", "SENTINEL", "--text=SENTINEL"],
         ["--json=[Redacted input]", "--text", "[Redacted input]", "--text=[Redacted input]"]),
        (["--Access-Token", "SENTINEL", "--odd-secret-shape=SENTINEL", ""],
         ["--Access-Token", "[Redacted input]", "--odd-secret-shape=[Redacted input]", ""]),
        (["otbr-restapi", "--log-thread-secrets", "devices", "list"],
         ["otbr-restapi", "--log-thread-secrets", "devices", "list"]),
        (["source-probe", "--json=SENTINEL", "--source", "otbr-cli"],
         ["source-probe", "--json=[Redacted input]", "--source", "otbr-cli"]),
        (["node", "dataset", "active", "get", "--text=SENTINEL"],
         ["node", "dataset", "active", "get", "--text=[Redacted input]"]),
    ],
)
def test_command_aware_args(args, expected):
    assert redact_command_args(args) == expected


@pytest.mark.parametrize(
    "text",
    [
        '{"NeTwOrK_KeY":"SENTINEL words", "nested":{"PSKC":"SENTINEL"}}',
        'Network Key: "SENTINEL two\\nwords"\nPSKc: SENTINEL',
        "password='SENTINEL with spaces\nand newline'",
        "https://user:SENTINEL@example.test/path?access_token=SENTINEL&name=mesh",
        "custom://SENTINEL@example.test/",
        "accessToken=SENTINEL",
        '{"credentials":["SENTINEL", "SENTINEL two"]}',
        '{"password":{"value":"SENTINEL", "other":"SENTINEL"}}',
        'password="SENTINEL with unclosed quotation',
    ],
)
def test_routine_text_redacts_supported_secrets(text):
    assert "SENTINEL" not in redact_sensitive_text(text)


def test_events_escape_values_and_preserve_identifiers(monkeypatch, caplog, capsys):
    monkeypatch.setenv("TD_RUN_CMD", 'run-1"\nforged=yes')
    monkeypatch.setenv("TD_LOG_THREAD_SECRETS", "1")
    caplog.set_level(logging.INFO)
    log_event(
        "target_progress", source="otbr-restapi", command="diagnostics fetch-all",
        stage="initial", target="0011223344556677",
        detail='two words"\nPSKc: SENTINEL', current=1, total=2, elapsed_s=0.25,
    )
    message = caplog.records[-1].getMessage()
    assert "\n" not in message
    assert "SENTINEL" not in message
    assert "0011223344556677" in message
    assert message.rsplit("elapsed_s=", 1)[1] == "0.250"
    detail = message.split("detail=", 1)[1].split(" current=", 1)[0]
    assert isinstance(json.loads(detail), str)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "elapsed,expected",
    [
        (0, "0.000"),
        (1, "1.000"),
        (0.25, "0.250"),
        (0.123456789, "0.123"),
        (0.123987654, "0.124"),
        (9.9999, "10.000"),
        (0.00000001, "0.000"),
        (1234567.890123, "1234567.890"),
        (None, "null"),
        (False, "false"),
        ("unavailable", '"unavailable"'),
        (float("inf"), "Infinity"),
        (float("-inf"), "-Infinity"),
        (float("nan"), "NaN"),
    ],
)
def test_event_elapsed_seconds_have_three_decimal_places(elapsed, expected):
    message = format_event(
        "operation_end", source="otbr-cli", command="test", stage="collection",
        elapsed_s=elapsed, duration_s=0.123456789,
        metadata={"elapsed_s": 0.123456789},
    )

    encoded = message.split("elapsed_s=", 1)[1].split(" ", 1)[0]
    assert encoded == expected
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        assert isinstance(json.loads(encoded), float)
    assert "duration_s=0.123456789 " in message
    assert json.loads(message.split("metadata=", 1)[1]) == {"elapsed_s": 0.123456789}


def test_event_argv_keeps_boundaries(monkeypatch):
    monkeypatch.delenv("TD_RUN_CMD", raising=False)
    args = ["source-probe", "--json", "", "two words", 'quote"\nnewline']
    message = format_event(
        "command_end", source="otbr-cli", command="source-probe", stage="probe",
        argv=redact_command_args(args),
    )
    assert "run_cmd=" not in message
    encoded = message.split("argv=", 1)[1]
    assert json.loads(encoded) == args
    assert "\n" not in message


@pytest.mark.parametrize("outcome", ["success", "timeout", "cancel"])
def test_webserver_existing_log_paths_remain_redacted(monkeypatch, caplog, tmp_path, outcome):
    import td_webserver

    process = MagicMock()
    process.returncode = 0 if outcome == "success" else None
    process.communicate = AsyncMock(return_value=(b"", b""))
    if outcome != "success":
        error = asyncio.TimeoutError() if outcome == "timeout" else asyncio.CancelledError()
        process.communicate.side_effect = [error, (b"", b"")]
    create = AsyncMock(return_value=process)
    monkeypatch.setattr(td_webserver.asyncio, "create_subprocess_exec", create)
    caplog.set_level(logging.DEBUG)
    args = [
        "otbr-restapi", "--log-thread-secrets", "node", "dataset", "active", "set",
        "--json", '{"networkKey":"SENTINEL"}',
    ]

    async def run():
        if outcome == "success":
            assert await td_webserver.run_td_cli(args, tmp_path) == 0
        else:
            with pytest.raises(type(error)):
                await td_webserver.run_td_cli(args, tmp_path, timeout_s=1)

    asyncio.run(run())
    assert "SENTINEL" not in caplog.text
    assert "[Redacted input]" in caplog.text
    assert create.call_args.args[-1] == args[-1]
