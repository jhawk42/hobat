from __future__ import annotations

import argparse
from contextlib import contextmanager
from copy import copy
import errno
import json
import logging
from logging.handlers import QueueHandler, QueueListener
import math
import os
from pathlib import Path
import queue
import re
import stat
import sys
import threading
import time
from collections.abc import Iterator

from otbr_restapi_util import (
    redact_sensitive_payload as _redact_sensitive_payload,
    redact_sensitive_text as _redact_sensitive_text,
)

TD_DEBUG_LEVEL_ENV = "TD_DEBUG_LEVEL"
TD_LOG_TO_FILE_ENV = "TD_LOG_TO_FILE"
CLI_LOG_NAME = "td-cli.log"
SERVER_LOG_NAME = "td-web-server.log"
ROUTINE_LOG_NAMES = frozenset(
    name + suffix for name in (CLI_LOG_NAME, SERVER_LOG_NAME) for suffix in ("", ".1")
)
RUN_COMMAND_ENV = "TD_RUN_CMD"
_LOG_FORMAT = "[%(asctime)s] %(levelname)s: %(message)s"
_MAX_FILE_BYTES = 20 * 1024 * 1024
_MAX_RECORD_BYTES = 64 * 1024
_FILE_QUEUE_SIZE = 10_000
_FILE_SHUTDOWN_SECONDS = 2.0
_DIAGNOSTIC_INTERVAL = 60.0
_HEADER_SECRET = re.compile(
    r"""(?im)(["']?\b(?:proxy-authorization|authorization|set-cookie|cookie|
    x-api-key|api-key)["']?\s*[:=]\s*)[^\r\n]+""",
    re.VERBOSE,
)
_QUERY_STRING = re.compile(r"""(?<=\S)\?[^\s"'<>#]+""")
_FILE_REDACTION_HINT = re.compile(
    r"://|credential|network|passphrase|password|psk|secret|token", re.IGNORECASE,
)
_SENSITIVE_OPTION = re.compile(
    r"credential|networkkey|passphrase|password|pskc|pskd|secret|token",
    re.IGNORECASE,
)
_LABELED_SECRET = re.compile(
    r"""(?ix)(["']?\b[\w-]*(?:credential|network[\s_-]*key|passphrase|password|
    pskc|pskd|secret|token)[\w-]*\b["']?\s*[:=]\s*)
    ("(?:\\.|[^"\\])*(?:"|$)|'(?:\\.|[^'\\])*(?:'|$)|
    (?![\[{"'])[^\s,;}]+)"""
)
_URI_CREDENTIALS = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s?#]*@")
_URI_SECRET = re.compile(
    r"(?i)([?&][^=&\s]*(?:credential|network[_-]*key|passphrase|password|"
    r"pskc|pskd|secret|token)[^=&\s]*=)[^&#\s]*"
)
_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


def configure_logging(args: argparse.Namespace, parser: argparse.ArgumentParser) -> int:
    """Apply CLI > environment > INFO logging precedence to the root logger."""
    if getattr(args, "debug", False):
        level = logging.DEBUG
    elif getattr(args, "verbose", False):
        level = logging.INFO
    else:
        configured = os.environ.get(TD_DEBUG_LEVEL_ENV)
        if configured is None:
            level = logging.INFO
        else:
            level_name = configured.strip().upper()
            if level_name not in _LOG_LEVELS:
                parser.error(
                    f"Invalid {TD_DEBUG_LEVEL_ENV}; accepted values: "
                    "DEBUG, INFO, WARNING, ERROR."
                )
            level = _LOG_LEVELS[level_name]

    logging.basicConfig(level=level, format=_LOG_FORMAT)
    logging.getLogger().setLevel(level)
    return level


def file_logging_enabled(parser: argparse.ArgumentParser) -> bool:
    configured = os.environ.get(TD_LOG_TO_FILE_ENV, "1")
    if configured not in ("0", "1"):
        parser.error(f"Invalid {TD_LOG_TO_FILE_ENV}; accepted values: 0, 1.")
    return configured == "1"


def _file_diagnostic(path: Path, message: str) -> None:
    try:
        print(f"Hobat file logging ({str(path)!r}): {message}", file=sys.stderr)
    except (OSError, ValueError):
        pass  # There is no other diagnostic stream if stderr itself failed.


class _AppendLog:
    def __init__(self, path: Path):
        self.path = path
        self.formatter = logging.Formatter(_LOG_FORMAT)
        self.fd: int | None = None
        self.identity: tuple[int, int] | None = None
        self.next_error = 0.0

    def close(self) -> None:
        if self.fd is not None:
            fd, self.fd = self.fd, None
            try:
                os.close(fd)
            except OSError as exc:
                self._report_error("close failed", exc)

    def _report_error(self, action: str, exc: Exception) -> None:
        now = time.monotonic()
        if now >= self.next_error:
            self.next_error = now + _DIAGNOSTIC_INTERVAL
            reason = exc.strerror if isinstance(exc, OSError) else None
            _file_diagnostic(self.path, f"{action}: {reason or type(exc).__name__}")

    def _open(self) -> int:
        self.close()
        fd = os.open(
            self.path,
            os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
            | os.O_NONBLOCK | os.O_CLOEXEC,
            0o600,
        )
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                raise OSError(errno.EINVAL, "destination is not a regular file")
        except OSError:
            os.close(fd)
            raise
        self.fd = fd
        self.identity = info.st_dev, info.st_ino
        return fd

    def _destination(self) -> int:
        fd = self.fd
        if fd is not None:
            try:
                info = self.path.lstat()
            except FileNotFoundError:
                fd = None
            else:
                if (info.st_dev, info.st_ino) != self.identity:
                    fd = None
        if fd is None:
            fd = self._open()
        if os.fstat(fd).st_size >= _MAX_FILE_BYTES:
            try:
                os.replace(self.path, self.path.with_name(self.path.name + ".1"))
            except FileNotFoundError:
                pass  # A concurrent rotation already moved the active file.
            fd = self._open()
        return fd

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.formatter.format(copy(record))
            lower = text.lower()
            if "authorization" in lower or "cookie" in lower or "api-key" in lower:
                text = _HEADER_SECRET.sub(r"\1[Redacted]", text)
            if "?" in text:
                text = _QUERY_STRING.sub("?[Redacted]", text)
            if _FILE_REDACTION_HINT.search(text):
                text = redact_sensitive_text(text)
            data = text.encode("utf-8", errors="backslashreplace")
            if len(data) >= _MAX_RECORD_BYTES:
                # Leave space for the marker and don't split a UTF-8 character.
                prefix = data[:_MAX_RECORD_BYTES - 1]
                while True:
                    marker = f" [truncated {len(data) - len(prefix)} bytes]".encode()
                    if len(prefix) + len(marker) + 1 <= _MAX_RECORD_BYTES:
                        break
                    prefix = prefix[:_MAX_RECORD_BYTES - len(marker) - 1]
                    prefix = prefix.decode("utf-8", errors="ignore").encode("utf-8")
                data = prefix + marker
            data += b"\n"
            if os.write(self._destination(), data) != len(data):
                raise OSError(errno.EIO, "short append")
        except (OSError, RecursionError, TypeError, ValueError) as exc:
            self._report_error("record not written", exc)


def _file_record_allowed(record: logging.LogRecord) -> bool:
    return not getattr(record, "td_file_omit", False)


class _FileHandler(logging.Handler):
    td_file_handler = True

    def __init__(self, sink: _AppendLog):
        super().__init__()
        self.sink = sink
        self.accepting = True
        self.addFilter(_file_record_allowed)

    def emit(self, record: logging.LogRecord) -> None:
        if self.accepting:
            self.sink.emit(record)

    def close(self) -> None:
        with self.lock:
            self.accepting = False
            self.sink.close()
            super().close()


class _FileListener(QueueListener):
    def __init__(self, records: queue.Queue, sink: _AppendLog):
        super().__init__(records)
        self.sink = sink
        self.lock = threading.Lock()
        self.dropped = 0
        self.unreported = 0
        self.next_report = 0.0
        self.aborted = threading.Event()
        self.shutdown_dropped = 0

    def note_drop(self) -> None:
        with self.lock:
            self.dropped += 1
            self.unreported += 1

    def _report_drops(self, drained: bool, *, shutdown: bool = False) -> None:
        with self.lock:
            dropped = self.dropped
            pending = self.unreported
            now = time.monotonic()
            report = pending > 0 and (shutdown or now >= self.next_report)
            if report:
                self.next_report = now + _DIAGNOSTIC_INTERVAL
                self.unreported = 0
            if drained:
                self.dropped = 0
        if report:
            _file_diagnostic(self.sink.path, f"queue overflow: {pending} file records dropped")
        if drained and dropped:
            self.sink.emit(logging.LogRecord(
                __name__, logging.WARNING, __file__, 0,
                "File logging queue overflow: %d file records dropped", (dropped,), None,
            ))

    def handle(self, record: logging.LogRecord) -> None:
        if self.aborted.is_set():
            with self.lock:
                self.shutdown_dropped += 1
            return
        self.sink.emit(record)
        if not self.aborted.is_set():
            self._report_drops(self.queue.empty())

    def _monitor(self) -> None:
        try:
            super()._monitor()
            if not self.aborted.is_set():
                self._report_drops(drained=True, shutdown=True)
        finally:
            self.sink.close()

    def finish(self) -> None:
        self.enqueue_sentinel()
        thread = self._thread
        assert thread is not None
        thread.join(_FILE_SHUTDOWN_SECONDS)
        if thread.is_alive():
            self.aborted.set()
            discarded = 0
            while True:
                try:
                    record = self.queue.get_nowait()
                except queue.Empty:
                    break
                self.queue.task_done()
                if record is self._sentinel:
                    self.enqueue_sentinel()
                    break
                discarded += 1
            with self.lock:
                overflow = self.dropped
                discarded += self.shutdown_dropped
            _file_diagnostic(
                self.sink.path,
                f"shutdown flush timed out: {discarded} queued records discarded, "
                f"{overflow} pending overflow drops; an in-flight write may not finish",
            )


class _QueuedFileHandler(QueueHandler):
    td_file_handler = True

    def __init__(self, listener: _FileListener):
        super().__init__(listener.queue)
        self.listener = listener
        self.accepting = True
        self.addFilter(_file_record_allowed)

    def prepare(self, record: logging.LogRecord) -> logging.LogRecord:
        return copy(record)

    def enqueue(self, record: logging.LogRecord) -> None:
        if not self.accepting:
            return
        # Reserve one queue slot for the shutdown sentinel.
        if self.queue.qsize() >= _FILE_QUEUE_SIZE:
            self.listener.note_drop()
        else:
            self.queue.put_nowait(record)


@contextmanager
def routine_file_logging(
    data_dir: Path, name: str, *, queued: bool = False,
) -> Iterator[None]:
    root = logging.getLogger()
    path = data_dir / name
    if any(getattr(handler, "td_file_handler", False) for handler in root.handlers):
        yield
        return
    if data_dir.resolve().is_relative_to(Path(__file__).resolve().parent):
        _file_diagnostic(path, "refusing to write under the web static root")
        yield
        return

    sink = _AppendLog(path)
    listener = None
    if queued:
        listener = _FileListener(queue.Queue(_FILE_QUEUE_SIZE + 1), sink)
        handler = _QueuedFileHandler(listener)
        listener.start()
    else:
        handler = _FileHandler(sink)
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        if isinstance(handler, _QueuedFileHandler):
            with handler.lock:
                handler.accepting = False
        try:
            if listener is not None:
                listener.finish()
        finally:
            handler.close()


def redact_sensitive_text(text: str) -> str:
    """Redact sensitive-key values in structured or ordinary diagnostic text."""
    text = _URI_CREDENTIALS.sub(r"\1[Redacted]@", text)
    text = _URI_SECRET.sub(r"\1[Redacted]", text)
    # Handle quoted whitespace before the transport redactor processes JSON.
    text = _LABELED_SECRET.sub(r'\1"[Redacted]"', text)
    return _redact_sensitive_text(text)


def redact_sensitive_output(text: str) -> str:
    """Sanitize captured child output while retaining non-secret diagnostics."""
    return redact_sensitive_text(text)


def redact_command_args(args: list[str]) -> list[str]:
    """Keep command evidence while omitting inline dataset bodies from logs."""
    safe_args: list[str] = []
    redact_next = False
    dataset_write = any(
        args[index:index + 4] == ["node", "dataset", "active", "set"]
        for index in range(len(args))
    )
    json_flag = any(
        command in args
        for command in ("source-probe", "health", "system", "unify-dataset")
    ) or ("otbr-cli" in args and "device" in args)
    text_flag = any(
        args[index:index + 4] == ["node", "dataset", "active", "get"]
        for index in range(len(args))
    )
    for argument in args:
        option = argument.split("=", 1)[0]
        sensitive_option = (
            option != "--log-thread-secrets"
            and option.startswith("-")
            and _SENSITIVE_OPTION.search(
                option.replace("-", "").replace("_", "")
            )
        )
        payload_option = (
            option == "--json" and (dataset_write or not json_flag)
        ) or (option == "--text" and not text_flag) or argument.startswith(
            ("--json=", "--text=")
        )
        if redact_next:
            safe_args.append("[Redacted input]")
            redact_next = False
        elif sensitive_option or payload_option:
            if "=" in argument:
                safe_args.append(f"{option}=[Redacted input]")
            else:
                safe_args.append(option)
                redact_next = True
        else:
            safe_args.append(redact_sensitive_text(argument))
    return safe_args


def format_event(
    event: str, *, source: str, command: str, stage: str, **fields: object
) -> str:
    """Render log-only facts with escaped values and optional wrapper correlation."""
    values: dict[str, object] = {"event": event}
    run_cmd = os.environ.get(RUN_COMMAND_ENV)
    if run_cmd:
        values["run_cmd"] = run_cmd
    values.update(source=source, command=command, stage=stage)
    values.update(fields)
    parts: list[str] = []
    for key, value in values.items():
        if (
            key == "elapsed_s"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
        ):
            encoded = f"{value:.3f}"
        else:
            encoded = json.dumps(
                _safe_event_value(value), ensure_ascii=True, separators=(",", ":")
            )
        parts.append(f"{key}={encoded}")
    return " ".join(parts)


def _safe_event_value(value: object) -> object:
    if isinstance(value, str):
        return redact_sensitive_text(value)
    if isinstance(value, dict):
        return {
            key: _safe_event_value(item)
            for key, item in _redact_sensitive_payload(value).items()
        }
    if isinstance(value, (list, tuple)):
        return [_safe_event_value(item) for item in value]
    return value


def log_event(
    event: str, *, source: str, command: str, stage: str, **fields: object
) -> None:
    """Send collector facts through the configured logger, never JSON stdout."""
    logging.info(
        "%s", format_event(event, source=source, command=command, stage=stage, **fields)
    )