from __future__ import annotations

import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

import pytest

import td_capture


_LAUNCHER = [sys.executable, td_capture.__file__]
_PREFIX = b"td_capture: private capture directory: "


def _capture_path(line: bytes, request) -> Path:
    assert line.startswith(_PREFIX), line
    directory = Path(os.fsdecode(line[len(_PREFIX):].strip()))
    assert directory.name.startswith("hobat-capture-")
    assert directory.parent in (Path("/tmp").resolve(), Path("/var/tmp").resolve())

    def cleanup():
        for name in ("stdout.capture", "stderr.capture"):
            (directory / name).unlink(missing_ok=True)
        directory.rmdir()

    request.addfinalizer(cleanup)
    return directory


def test_capture_keeps_stdin_and_binary_streams_and_failing_status(request):
    script = """
import os, sys, threading
print('restore prompt', file=sys.stderr, flush=True)
assert input() == 'yes'
a = threading.Thread(target=os.write, args=(1, b'{"yes": true}\\n' + b'\\x00' * 300000))
b = threading.Thread(target=os.write, args=(2, b'\\xff' * 300000))
a.start()
b.start()
a.join()
b.join()
raise SystemExit(17)
"""
    result = subprocess.run(
        [*_LAUNCHER, "--max-bytes", "100000", "--", sys.executable, "-c", script,
         "--datadir", "/tmp"],
        input=b"yes\n", capture_output=True, timeout=10,
    )
    lines = result.stderr.split(b"\n", 2)
    directory = _capture_path(lines[1], request)
    assert directory.parent != Path("/tmp").resolve()
    assert result.returncode == 17
    assert b"raw output can contain credentials" in lines[0]
    assert result.stdout == b'{"yes": true}\n' + b"\0" * 300_000
    stderr = lines[2]
    assert stderr.startswith(b"restore prompt\n")
    for name in (b"stdout", b"stderr"):
        diagnostic = b"td_capture: " + name + b" capture truncated at the configured byte limit\n"
        assert stderr.count(diagnostic) == 1
        stderr = stderr.replace(diagnostic, b"")
    assert stderr == b"restore prompt\n" + b"\xff" * 300_000
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    for name, expected in (("stdout", result.stdout), ("stderr", stderr)):
        copy = directory / f"{name}.capture"
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert copy.read_bytes() == expected[:100_000]


@pytest.mark.parametrize(("signum", "custom_handler"), [
    (signal.SIGINT, False), (signal.SIGINT, True), (signal.SIGTERM, False),
])
def test_capture_forwards_real_signals_and_preserves_status(request, signum, custom_handler):
    script = """
import signal, sys
def on_interrupt(*_):
    print('Interrupted.', file=sys.stderr, flush=True)
    raise SystemExit(130)
signal.signal(signal.SIGINT, on_interrupt if sys.argv[1] == 'True' else signal.SIG_DFL)
print('ready', flush=True)
signal.pause()
"""
    child = subprocess.Popen(
        [*_LAUNCHER, "--", sys.executable, "-c", script, str(custom_handler)],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    with child:
        try:
            assert b"raw output" in child.stderr.readline()
            directory = _capture_path(child.stderr.readline(), request)
            assert child.stdout.readline() == b"ready\n"
            child.send_signal(signum)
            stdout, stderr = child.communicate(timeout=5)
            assert stdout == b""
            assert child.returncode == 128 + signum
            assert stderr == (b"Interrupted.\n" if custom_handler else b"")
            assert (directory / "stdout.capture").read_bytes() == b"ready\n"
            assert (directory / "stderr.capture").read_bytes() == stderr
        finally:
            if child.poll() is None:
                child.terminate()


def test_capture_write_failure_keeps_forwarding(monkeypatch, tmp_path, capfd):
    old_write = td_capture.os.write

    def write(fd, data):
        if fd not in (1, 2):
            raise OSError("synthetic capture I/O failure")
        return old_write(fd, data)

    monkeypatch.setattr(td_capture, "_capture_dir", lambda command: tmp_path)
    monkeypatch.setattr(td_capture.os, "write", write)
    code = "import sys; print('JSON'); print('progress', file=sys.stderr); sys.exit(3)"
    assert td_capture.main(["--", sys.executable, "-c", code]) == 3
    out, err = capfd.readouterr()
    assert out == "JSON\n"
    assert "progress\n" in err
    assert err.count("capture write failed: synthetic capture I/O failure") == 2


def test_capture_bounds_drain_when_descendant_keeps_pipes_open(request):
    script = """
import subprocess, sys
subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])
print('parent output')
raise SystemExit(7)
"""
    start = time.monotonic()
    result = subprocess.run(
        [*_LAUNCHER, "--", sys.executable, "-c", script],
        capture_output=True, timeout=8,
    )
    directory = _capture_path(result.stderr.splitlines()[1], request)
    assert time.monotonic() - start < 6
    assert result.returncode == 7
    assert result.stdout == (directory / "stdout.capture").read_bytes() == b"parent output\n"
    assert b"output drain timed out" in result.stderr


def test_capture_server_does_not_unwrap_child_pipes(tmp_path, request):
    (tmp_path / "td_cli.py").write_text("import sys; print('piped child'); print('piped stderr', file=sys.stderr)")
    script = """
import asyncio, sys
from pathlib import Path
import td_webserver
td_webserver.__file__ = str(Path(sys.argv[1]) / 'td_webserver.py')
rc, out, err, _ = asyncio.run(td_webserver.run_device_action_cli(
    [], Path(sys.argv[1]), timeout_s=5,
))
assert (rc, out, err) == (0, b'piped child\\n', b'piped stderr\\n')
print('server output')
"""
    result = subprocess.run(
        [*_LAUNCHER, "--", sys.executable, "-c", script, str(tmp_path)],
        env={**os.environ, "PYTHONPATH": str(Path(td_capture.__file__).parent)},
        capture_output=True, timeout=10, check=True,
    )
    directory = _capture_path(result.stderr.splitlines()[1], request)
    assert (directory / "stdout.capture").read_bytes() == result.stdout == b"server output\n"
    assert (directory / "stderr.capture").read_bytes() == b""
