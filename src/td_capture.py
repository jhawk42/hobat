"""Opt-in, bounded copies of a child process's stdout and stderr."""

from __future__ import annotations

import argparse
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from typing import BinaryIO

from util_data import parse_datadir_from_argv, resolve_data_dir_with_source


_DEFAULT_MAX_BYTES = 16 * 1024 * 1024
_GRACE_SECONDS = 2.0
_POLL_SECONDS = 0.05


def _diagnostic(message: str) -> None:
    try:
        _write_all(2, f"td_capture: {message}\n".encode("utf-8", errors="backslashreplace"))
    except OSError:
        pass  # There is no other diagnostic stream if stderr itself failed.


def _capture_dir(command: list[str]) -> Path:
    excluded = {
        resolve_data_dir_with_source(create_default=False).path,
        Path(__file__).resolve().parent,
    }
    # CLI and server parsers need not choose the same occurrence of --datadir.
    for index, arg in enumerate(command):
        if arg.partition("=")[0] == "--datadir":
            value = parse_datadir_from_argv(command[index:index + 2])
            excluded.add(resolve_data_dir_with_source(value, create_default=False).path)
    if "system" in command and "backups" in command:
        for index, arg in enumerate(command):
            key, sep, value = arg.partition("=")
            if key in ("--input", "--output"):
                path = value if sep else (
                    command[index + 1] if index + 1 < len(command) else ""
                )
                if path:
                    excluded.add(Path(path).resolve())
    errors = []
    for candidate in (Path("/tmp"), Path("/var/tmp")):
        directory = candidate.resolve()
        if any(directory.is_relative_to(root) for root in excluded):
            continue
        try:
            return Path(tempfile.mkdtemp(prefix="hobat-capture-", dir=directory))
        except OSError as exc:
            errors.append(f"{directory}: {exc.strerror}")
    if errors:
        raise OSError("; ".join(errors))
    raise OSError("no private temporary location outside data, backups, and web files")


def _write_all(fd: int, data: bytes) -> None:
    remaining = memoryview(data)
    while remaining:
        count = os.write(fd, remaining)
        if not count:
            raise OSError("short write")
        remaining = remaining[count:]


def _copy_stream(
    source: BinaryIO, destination: int, capture: Path | None, limit: int,
) -> None:
    name = "stdout" if destination == 1 else "stderr"
    fd = None
    truncated = False
    forward = True
    try:
        if capture is not None:
            try:
                fd = os.open(
                    capture, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600,
                )
            except OSError as exc:
                _diagnostic(f"{name} capture unavailable: {exc}")
        with source:
            while chunk := source.read(64 * 1024):
                if fd is not None:
                    try:
                        captured = chunk[:limit]
                        _write_all(fd, captured)
                        limit -= len(captured)
                        truncated |= len(captured) < len(chunk)
                    except OSError as exc:
                        _diagnostic(f"{name} capture write failed: {exc}")
                        failed_fd, fd = fd, None
                        _close_capture(failed_fd, name)
                if forward:
                    try:
                        _write_all(destination, chunk)
                    except OSError as exc:
                        _diagnostic(f"forwarding {name} failed: {exc}")
                        forward = False
    except OSError as exc:
        _diagnostic(f"reading child {name} failed: {exc}")
    finally:
        if fd is not None:
            _close_capture(fd, name)
        if truncated:
            _diagnostic(f"{name} capture truncated at the configured byte limit")


def _close_capture(fd: int, name: str) -> None:
    try:
        os.close(fd)
    except OSError as exc:
        _diagnostic(f"closing {name} capture failed: {exc}")


def _run(command: list[str], capture_dir: Path | None, limit: int) -> int:
    received: int | None = None

    def defer_signal(signum: int, _frame: object) -> None:
        nonlocal received
        if received is None:
            received = signum

    old_handlers = {
        sig: signal.signal(sig, defer_signal) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        try:
            child = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                start_new_session=True, bufsize=0,
            )
        except OSError as exc:
            _diagnostic(f"cannot start command: {exc}")
            return 127 if isinstance(exc, FileNotFoundError) else 126

        def signal_group(signum: int) -> None:
            try:
                os.killpg(child.pid, signum)
            except ProcessLookupError:
                pass
            except OSError as exc:
                _diagnostic(f"cannot signal child process group: {exc}")

        readers = []
        for number, name, source in (
            (1, "stdout", child.stdout), (2, "stderr", child.stderr),
        ):
            assert source is not None
            path = capture_dir / f"{name}.capture" if capture_dir is not None else None
            reader = threading.Thread(
                target=_copy_stream, args=(source, number, path, limit), daemon=True,
            )
            reader.start()
            readers.append(reader)

        signal_deadline = None
        exit_deadline = None
        reaping_deadline = None
        while True:
            now = time.monotonic()
            if received is not None and signal_deadline is None:
                signal_group(received)
                signal_deadline = now + _GRACE_SECONDS
            rc = child.poll()
            if rc is not None:
                if not any(reader.is_alive() for reader in readers):
                    return rc if rc >= 0 else 128 - rc
                if exit_deadline is None:
                    exit_deadline = now + _GRACE_SECONDS
                if now >= exit_deadline:
                    signal_group(signal.SIGKILL)
                    _diagnostic("output drain timed out; transcripts may be incomplete")
                    return rc if rc >= 0 else 128 - rc
            elif reaping_deadline is not None and now >= reaping_deadline:
                _diagnostic("child did not exit after SIGKILL; status unavailable")
                return 125
            elif signal_deadline is not None and now >= signal_deadline and reaping_deadline is None:
                _diagnostic("child did not exit after forwarded signal; sending SIGKILL")
                signal_group(signal.SIGKILL)
                reaping_deadline = now + _GRACE_SECONDS
            # While the child is running the readers, not the supervisor, own both pipes.
            time.sleep(_POLL_SECONDS)
    finally:
        for sig, handler in old_handlers.items():
            signal.signal(sig, handler)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        usage="%(prog)s [--max-bytes N] -- command [args ...]",
        description="Forward a command's streams and save private, raw troubleshooting copies.",
    )
    parser.add_argument("--max-bytes", type=int, default=_DEFAULT_MAX_BYTES,
                        help=f"cap per stream (default: {_DEFAULT_MAX_BYTES} bytes)")
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args(argv)
    if len(args.command) < 2 or args.command[0] != "--":
        parser.error("a command preceded by -- is required")
    if args.max_bytes <= 0:
        parser.error("--max-bytes must be a positive integer")
    if os.name != "posix":
        parser.error("the capture launcher requires a POSIX operating system")
    command = args.command[1:]

    _diagnostic("raw output can contain credentials; review before sharing and delete after use")
    try:
        capture_dir = _capture_dir(command)
    except (OSError, RuntimeError) as exc:
        _diagnostic(f"capture unavailable; forwarding output only: {exc}")
        capture_dir = None
    else:
        _diagnostic(f"private capture directory: {capture_dir}")
    return _run(command, capture_dir, args.max_bytes)


if __name__ == "__main__":
    raise SystemExit(main())
