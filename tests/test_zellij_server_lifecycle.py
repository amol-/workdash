"""Server-lifecycle tests that need a private Zellij server per test.

These exercise killing the Zellij server itself and EXITED-session
resurrection, so each runs against its own private socket dir instead of the
session-wide shared server used by the rest of the suite.
"""

import errno
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from capture import drive, zellij_teardown
from capture.zellij_teardown import ZellijTeardownError, teardown_zellij

import zellij_test_teardown
from test_zellij_integration import (
    ZELLIJ_TEST_CONFIG,
    _approve_workdash_plugin,
    _assert_workdash_plugin_hidden,
    _cleanup_sessions,
    _dashboard_startup_environment,
    _private_socket_dir,
    _private_zellij_env,
    _select_workdash_plugin_prompt,
    _session_name_for_address,
    _shared_zellij_env,
    _start_dashboard_terminal,
    _start_live_zellij_session,
    _wait_for_initial_pty_output,
    _workdash_plugin_panes,
)
from test_zellij_integration import (
    private_live_zellij_session as live_zellij_session,
)
from zellij_test_teardown import (
    live_processes,
    reap_owned_zellij_processes,
    teardown_test_socket_dir,
    zellij_resurrection_stops,
    zellij_session_processes,
)

pytestmark = pytest.mark.private_zellij_server


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("case", ["healthy", "failed-delete", "failed-delete-ps", "unverifiable"])
def test_worker_teardown_removes_owned_processes(tmp_path, monkeypatch, case):
    if case == "failed-delete-ps":
        _install_renamed_zellij(tmp_path / "bin", monkeypatch)
    elif sys.platform != "linux":
        pytest.skip("Linux directory discovery")
    zellij = shutil.which("zellij")
    config = tmp_path / "zellij.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    shell = tmp_path / "shell"
    shell.write_text(
        "#!/bin/sh\ntrap '' HUP\nsleep 120 &\n"
        'echo "$$ $!" > "$XDG_CACHE_HOME/pids"\n'
        'echo "pane-ready"\nwait\n'
    )
    shell.chmod(0o700)
    name = "cleanup-test"
    clients = []
    owned = {}
    run = subprocess.run
    run_teardown = zellij_test_teardown._run_teardown_command
    kill = os.kill
    delete_attempted = False

    def start(directory, cache):
        cache.mkdir()
        env = {
            **os.environ,
            "ZELLIJ_SOCKET_DIR": directory,
            "ZELLIJ_CONFIG_FILE": str(config),
            "XDG_CACHE_HOME": str(cache),
            "TERM": "xterm-256color",
            "SHELL": str(shell),
        }
        pid, fd = _start_dashboard_terminal(zellij, env, "--session", name)
        clients.append((env, pid, fd))
        _wait_for_initial_pty_output(fd, b"pane-ready", timeout=15)
        pane, child = map(int, (cache / "pids").read_text().split())
        live = live_processes()
        server = live[pane].parent
        assert server > 1 and live[child].parent == pane
        pids = {server, pane, child}
        owned.update({(pid, live[pid].started): name for pid in pids})
        return env, server, pids

    with _private_socket_dir() as sockets, _private_socket_dir() as other_sockets:

        def during_teardown(command, **kwargs):
            nonlocal delete_attempted
            if command[1:2] == ["delete-session"]:
                if not delete_attempted:
                    assert _running_pids(expected_gone) == expected_gone, (
                        "owned processes exited before delete"
                    )
                delete_attempted = True
                if case in {"failed-delete", "failed-delete-ps", "unverifiable"}:
                    return subprocess.CompletedProcess(
                        command, 1, stderr=b"injected delete failure"
                    )
            return run_teardown(command, **kwargs)

        def refuse_server_kill(pid, sig):
            assert (pid, sig) != (owned_server, signal.SIGKILL), "delete did not stop the server"
            kill(pid, sig)

        try:
            foreign_env, _, foreign = start(other_sockets, tmp_path / "foreign-cache")
            _, owned_server, expected_gone = start(sockets, tmp_path / "owned-cache")
            socket_version = Path(sockets) / "contract_version_1"
            (socket_id,) = (path.name for path in socket_version.iterdir() if path.is_socket())
            if case in {"failed-delete", "unverifiable"}:
                # The server still runs after its socket disappears.
                socket_version.rename(Path(sockets) / "hidden")
            with monkeypatch.context() as fault:
                fault.setattr(zellij_test_teardown, "_run_teardown_command", during_teardown)
                if case == "failed-delete-ps" and sys.platform == "linux":
                    fault.setattr(zellij_teardown, "sys", SimpleNamespace(platform="darwin"))
                if case == "unverifiable":
                    (Path(sockets) / "executable").unlink()
                    fault.setattr(shutil, "which", lambda _: None)
                    with pytest.raises(
                        ZellijTeardownError, match=rf"surviving PIDs:.*\b{owned_server}\b"
                    ):
                        teardown_test_socket_dir(sockets)
                    assert (Path(sockets) / "hidden" / socket_id).is_socket()
                    assert _running_pids(expected_gone | foreign) == expected_gone | foreign
                    return
                if case == "healthy":
                    fault.setattr(os, "kill", refuse_server_kill)
                teardown_test_socket_dir(sockets)
            assert _running_pids(expected_gone | foreign) == foreign
            assert delete_attempted
            assert not Path(sockets).exists()
            answer = run(
                [zellij, "--session", name, "action", "list-panes", "--json"],
                env=foreign_env,
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            )
            assert any(not pane["is_plugin"] for pane in json.loads(answer.stdout))
        finally:
            reap_owned_zellij_processes(owned)
            for env, pid, fd in clients:
                _cleanup_sessions(zellij, env, [(name, pid, fd)])


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID fallback")
@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    "case",
    [
        "failed-delete",
        "wrapped-failed-delete",
        "relative-socket-dir",
        "late-child",
    ],
)
def test_site_capture_tears_down_real_zellij(tmp_path, monkeypatch, case):
    zellij = shutil.which("zellij")
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG + "serialization_interval 1\n")
    shell = tmp_path / "capture-shell"
    pids = tmp_path / "pids"
    launch_session = tmp_path / "launch-session"
    release = tmp_path / "fork-late-child"
    late_ready = tmp_path / "late-child-pid"
    late_fork = (
        f"while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.01; done\n"
        "sleep 120 &\n"
        "trap 'exit 0' HUP\n"
        f'echo "$!" > {shlex.quote(str(late_ready.with_suffix(".tmp")))}\n'
        f"mv {shlex.quote(str(late_ready.with_suffix('.tmp')))} {shlex.quote(str(late_ready))}\n"
        if case == "late-child"
        else ""
    )
    shell.write_text(
        "#!/bin/sh\ntrap '' HUP\nsleep 120 &\n"
        f'printf "%s" "$ZELLIJ_SESSION_NAME" > {shlex.quote(str(launch_session))}\n'
        f'echo "$PPID $$ $!" > {shlex.quote(str(pids))}\n'
        f"echo capture-pane-ready\n{late_fork}wait\n"
    )
    shell.chmod(0o700)
    with _private_socket_dir() as sockets:
        env = {
            **os.environ,
            "ZELLIJ_SOCKET_DIR": sockets,
            "ZELLIJ_CONFIG_FILE": str(config),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "TERM": "xterm-256color",
            "SHELL": str(shell),
        }
        if case == "wrapped-failed-delete":
            bin_dir = tmp_path / "wrapper-bin"
            bin_dir.mkdir()
            wrapper = bin_dir / "zellij"
            wrapper.write_text(f'#!/bin/sh\nexec {shlex.quote(zellij)} "$@"\n')
            wrapper.chmod(0o700)
            env["PATH"] = str(bin_dir) + os.pathsep + env["PATH"]
        elif case == "relative-socket-dir":
            monkeypatch.chdir(Path(sockets).parent)
            env["ZELLIJ_SOCKET_DIR"] = Path(sockets).name

        run = subprocess.run
        delete_attempted = False
        owned = {}

        def capture_steps():
            yield "until", ("capture-pane-ready", 10)
            # Keep emergency cleanup independent of capture's teardown path.
            live = live_processes()
            session = launch_session.read_text()
            for pid in map(int, pids.read_text().split()):
                owned[pid, live[pid].started] = session
            if case == "late-child":
                # Zellij needs its serialized session before delete can report success.
                deadline = time.monotonic() + 10
                while not any((tmp_path / "cache").rglob("session-layout.kdl")):
                    assert time.monotonic() < deadline, "Zellij did not serialize the session"
                    time.sleep(0.05)

        def run_during_capture(command, **kwargs):
            nonlocal delete_attempted
            if command[1:2] == ["delete-session"]:
                first_delete = not delete_attempted
                if first_delete:
                    capture_pids = {pid for pid, _ in owned}
                    assert capture_pids and _running_pids(capture_pids) == capture_pids, (
                        "capture processes were not live at delete"
                    )
                delete_attempted = True
                if case in {"failed-delete", "wrapped-failed-delete"}:
                    return subprocess.CompletedProcess(
                        command, 1, stderr=b"injected delete failure"
                    )
                if case == "late-child" and first_delete:
                    # Fork only after teardown has recorded the pane group.
                    release.touch()
                    deadline = time.monotonic() + 5
                    while not late_ready.exists():
                        assert time.monotonic() < deadline, "late child did not start"
                        time.sleep(0.01)
                    late_pid = int(late_ready.read_text())
                    server, pane, _ = map(int, pids.read_text().split())
                    live = live_processes()
                    owned[late_pid, live[late_pid].started] = launch_session.read_text()
                    assert live[late_pid].parent == pane
                    assert live[late_pid].pgid == live[pane].pgid == pane
                    result = run(command, **kwargs)
                    while server in (live := live_processes()) or pane in live:
                        assert time.monotonic() < deadline, "pane was not orphaned by deletion"
                        time.sleep(0.01)
                    assert late_pid in live and live[late_pid].parent != pane
                    return result
            return run(command, **kwargs)

        expected = (
            pytest.raises(ZellijTeardownError, match="Cannot verify Zellij teardown")
            if case == "wrapped-failed-delete"
            else nullcontext()
        )
        try:
            with patch.object(subprocess, "run", side_effect=run_during_capture), expected as error:
                drive.capture(
                    env,
                    (80, 24),
                    capture_steps(),
                    tmp_path / "capture.cast",
                )
            assert delete_attempted
            server, pane, child = map(int, pids.read_text().split())
            survivors = _running_pids({pid for pid, _ in owned})
            if case == "wrapped-failed-delete":
                assert sockets in str(error.value) and str(server) in str(error.value)
                assert survivors == {server, pane, child}
            else:
                assert not survivors
        finally:
            # Detached panes may no longer be discoverable through the server.
            reap_owned_zellij_processes(owned)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux PID fallback")
@pytest.mark.parametrize(
    ("fault", "reuse"),
    [
        ("timeout", None),
        ("timeout", "before-check"),
        ("verification-timeout", None),
        ("slow-scan", None),
        ("failed-delete", None),
    ],
)
def test_directory_teardown_rechecks_survivors_after_failed_delete(
    tmp_path, monkeypatch, fault, reuse
):
    zellij = sys.executable
    pid = os.getpid()
    proc = Path(f"/proc/{pid}")
    socket = tmp_path / "contract_version_1" / "test-session"
    read_text = Path.read_text
    read_bytes = Path.read_bytes
    iterdir = Path.iterdir
    comm, stat = (proc / "stat").read_text().rsplit(")", 1)
    fields = stat.split()
    fields[19] = str(int(fields[19]) + 1)
    replacement_stat = f"{comm}) {' '.join(fields)}\n"
    delete_failed = False
    fault_injected = False
    elapsed = 0
    in_snapshot = False
    process = "original"

    def run(command, **kwargs):
        nonlocal process, delete_failed, fault_injected, elapsed
        if command[0] == "ps":
            if delete_failed:
                if fault_injected and fault == "timeout":
                    assert process != "survivor", "retried discovery before cleaning recorded PIDs"
                if fault == "verification-timeout" or (fault == "timeout" and not fault_injected):
                    fault_injected = True
                    elapsed += kwargs["timeout"]
                    raise subprocess.TimeoutExpired(command, kwargs["timeout"])
                if fault == "slow-scan" and process == "survivor":
                    elapsed += 5.05
            listing = f"{pid} {zellij} --server {socket}\n" if process == "original" else ""
            return subprocess.CompletedProcess(command, 0, listing)
        assert command == [zellij, "delete-session", "--force", socket.name]
        assert not delete_failed
        delete_failed = True
        process = "survivor"
        return subprocess.CompletedProcess(command, 1, stderr=b"injected delete failure")

    def read_cmdline(path):
        if path == proc / "cmdline":
            return os.fsencode(zellij) + b"\0--server\0" + os.fsencode(socket) + b"\0"
        return read_bytes(path)

    def list_directory(path):
        nonlocal in_snapshot
        if path != proc.parent:
            yield from iterdir(path)
        elif process != "stopped":
            in_snapshot = True
            yield proc
            in_snapshot = False

    def read_stat(path, **kwargs):
        nonlocal process
        if path == proc / "stat":
            # Reuse the PID after a bulk snapshot but before the direct signal-time check.
            if process == "survivor" and not in_snapshot:
                if reuse == "before-check":
                    process = "replacement"
                    return replacement_stat
            elif process == "replacement":
                return replacement_stat
        return read_text(path, **kwargs)

    def stop_process(target, sig):
        nonlocal process
        assert target == pid and sig == signal.SIGKILL
        assert process == "survivor", "signaled the replacement process"
        process = "stopped"

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(Path, "iterdir", list_directory)
    monkeypatch.setattr(Path, "read_bytes", read_cmdline)
    monkeypatch.setattr(Path, "read_text", read_stat)

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(
        zellij_teardown, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep)
    )
    monkeypatch.setattr(os, "kill", stop_process)
    env = {"ZELLIJ_SOCKET_DIR": str(tmp_path)}
    if fault == "verification-timeout":
        with pytest.raises(ZellijTeardownError, match="timed out"):
            teardown_zellij(zellij, env)
    else:
        teardown_zellij(zellij, env)
    assert process == ("replacement" if reuse else "stopped")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux executable provenance")
@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("aliased", [False, True])
def test_directory_teardown_does_not_trust_server_argv(tmp_path, monkeypatch, aliased):
    zellij = shutil.which("zellij")
    pid = os.getpid()
    private = tmp_path / "private"
    private.mkdir()
    contract = private / "contract_version_1"
    if aliased:
        foreign = tmp_path / "foreign"
        foreign.mkdir()
        contract.symlink_to(foreign, target_is_directory=True)
    socket = contract / "test-session"
    run = subprocess.run
    read_bytes = Path.read_bytes

    def list_processes(command, **kwargs):
        if command[0] != "ps":
            pytest.fail(f"Tried to delete a session for a non-Zellij process: {command}")
        if "args=" in command:
            return subprocess.CompletedProcess(command, 0, f"{pid} {zellij} --server {socket}\n")
        return run(command, **kwargs)

    def read_cmdline(path):
        if path == Path(f"/proc/{pid}/cmdline"):
            return os.fsencode(zellij) + b"\0--server\0" + os.fsencode(socket) + b"\0"
        return read_bytes(path)

    monkeypatch.setattr(subprocess, "run", list_processes)
    monkeypatch.setattr(Path, "read_bytes", read_cmdline)
    with patch.object(os, "kill", side_effect=AssertionError("signaled an unowned process")):
        expected = (
            nullcontext()
            if aliased
            else pytest.raises(ZellijTeardownError, match=rf"surviving PIDs:.*\b{pid}\b")
        )
        with expected:
            teardown_zellij(zellij, {"ZELLIJ_SOCKET_DIR": str(private)})


def _running_pids(pids):
    """Probe recorded PIDs directly, independent of teardown's process discovery."""
    result = subprocess.run(
        ["ps", "-p", ",".join(map(str, sorted(pids))), "-o", "pid=", "-o", "stat="],
        capture_output=True,
        text=True,
        timeout=5,
    )
    if result.returncode == 1 and not (result.stdout or result.stderr):
        return set()  # No matching processes.
    result.check_returncode()
    return {
        int(pid)
        for pid, state in (line.split() for line in result.stdout.splitlines())
        if not state.startswith("Z")
    }


@pytest.mark.skipif(sys.platform != "linux", reason="Linux process lineage")
def test_owned_process_reaping_uses_current_lineage(monkeypatch):
    with subprocess.Popen(["sleep", "60"], start_new_session=True) as child:
        try:
            owned = {(child.pid, live_processes()[child.pid].started): "probe"}
            run = subprocess.run

            def stale_ps(command, **kwargs):
                result = run(command, **kwargs)
                if command[0] == "ps" and "ucomm=" in command:
                    lines = result.stdout.splitlines()
                    for index, line in enumerate(lines):
                        if line.lstrip().startswith(f"{child.pid} "):
                            pid, _, rest = line.split(maxsplit=2)
                            lines[index] = f"{pid} 1 {rest}"
                    result.stdout = "\n".join(lines)
                return result

            with monkeypatch.context() as fault:
                fault.setattr(subprocess, "run", stale_ps)
                reap_owned_zellij_processes(owned)
            assert child.wait(timeout=1) == -signal.SIGKILL
        finally:
            if child.poll() is None:
                child.kill()


def _install_renamed_zellij(bin_dir, monkeypatch):
    bin_dir.mkdir()
    # Keep the resolved name short enough for ps ucomm.
    binary = bin_dir / "test-mux"
    shutil.copy2(shutil.which("zellij"), binary)
    link = bin_dir / "zellij"
    link.symlink_to(binary)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
    return str(link)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    "case",
    [
        "normal",
        "failure",
        "ctrl-c",
        "ctrl-c-delete",
        "ctrl-c-scan",
        "ctrl-c-first-ps",
        "ctrl-c-verify",
        "late-child",
        "two-initial-ps-timeouts",
        "survivor",
        "renamed-binary",
        "long-tmpdir",
        pytest.param(
            "debug-server",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux server argv"),
        ),
        pytest.param(
            "non-ascii-binary-dir",
            marks=pytest.mark.skipif(sys.platform != "linux", reason="Linux ps C locale"),
        ),
    ],
)
def test_zellij_cleanup_kills_hup_ignoring_pane(tmp_path, monkeypatch, case):
    zellij = shutil.which("zellij")
    if case in {"renamed-binary", "non-ascii-binary-dir"}:
        bin_dir = tmp_path / "bin"
        if case == "non-ascii-binary-dir":
            bin_dir = tmp_path / "bin-è"
            monkeypatch.setenv("LC_ALL", "C")
        zellij = _install_renamed_zellij(bin_dir, monkeypatch)
    elif case == "long-tmpdir":
        long_tmpdir = tmp_path / ("long-" * 24)
        long_tmpdir.mkdir()
        monkeypatch.setenv("TMPDIR", str(long_tmpdir))
        monkeypatch.setattr(tempfile, "tempdir", None)

    body_error = {"failure": AssertionError, "ctrl-c": KeyboardInterrupt}.get(case)
    leave_survivor = case == "survivor"
    interrupt_cleanup = case.startswith("ctrl-c-")
    scans = initial_timeouts = 0
    sent_interrupt = post_delete_scan = deleted = False
    ready = tmp_path / "pane-pids"
    release = tmp_path / "fork-late-child"
    late_ready = tmp_path / "late-child-pid"
    owned = {}
    fallback = {}
    kill = os.kill
    run = subprocess.run
    run_teardown = zellij_test_teardown._run_teardown_command
    previous_socket_dir = os.environ.get("ZELLIJ_SOCKET_DIR")

    def kill_except_pane(pid, sig):
        if (pid, sig) != (pane_pid, signal.SIGKILL):
            kill(pid, sig)

    def run_during_teardown(command, **kwargs):
        nonlocal scans, sent_interrupt, post_delete_scan, initial_timeouts, deleted
        ps = command[0] == "ps"
        if case == "two-initial-ps-timeouts" and ps and initial_timeouts < 2:
            initial_timeouts += 1
            time.sleep(kwargs["timeout"])
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        delete = command == [zellij, "delete-session", "--force", name]
        scan = ps and "-U" in command and "args=" in command
        if scan:
            scans += 1
            post_delete_scan |= deleted
        if not sent_interrupt and (
            (case == "ctrl-c-first-ps" and ps)
            or (case == "ctrl-c-scan" and scan and scans == 2)
            or (case == "ctrl-c-delete" and delete)
            or (case == "ctrl-c-verify" and post_delete_scan and "ucomm=" in command)
        ):
            sent_interrupt = True
            kill(os.getpid(), signal.SIGINT)
        if delete and case == "late-child":
            # The pane cannot fork this child until cleanup has taken its last snapshot.
            release.touch()
            deadline = time.monotonic() + 5
            while not late_ready.exists():
                assert time.monotonic() < deadline, "late child did not start"
                time.sleep(0.01)
            late_pid = int(late_ready.read_text())
            live = live_processes()
            fallback[late_pid, live[late_pid].started] = name
            assert live[late_pid].parent == pane_pid
            assert os.getpgid(late_pid) == os.getpgid(pane_pid)
        result = (run_teardown if delete else run)(command, **kwargs)
        if delete:
            deleted = result.returncode == 0
            if case == "late-child":
                deadline = time.monotonic() + 5
                while server_pid in (live := live_processes()):
                    assert time.monotonic() < deadline, "Zellij server did not exit"
                    time.sleep(0.01)
                assert (late_pid, live[late_pid].started) in fallback
        return result

    def previous_interrupt_handler(signum, frame):
        assert signal.getsignal(signum) is previous_interrupt_handler
        raise KeyboardInterrupt("delivered to prior handler")

    if case == "ctrl-c-verify":
        expected = pytest.raises(KeyboardInterrupt, match="delivered to prior handler")
    elif interrupt_cleanup:
        expected = pytest.raises(KeyboardInterrupt)
    elif leave_survivor:
        expected = pytest.raises(AssertionError, match="Zellij cleanup left live processes")
    elif body_error:
        expected = pytest.raises(body_error, match="interrupted test body")
    else:
        expected = nullcontext()

    require_delete = case in {"ctrl-c-verify", "late-child", "two-initial-ps-timeouts"}
    config = tmp_path / "zellij.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG + "serialization_interval 1\n")
    original_handler = signal.getsignal(signal.SIGINT)
    prior_handler = (
        previous_interrupt_handler if case == "ctrl-c-verify" else signal.default_int_handler
    )
    try:
        with _private_zellij_env(monkeypatch) as session_env:
            with (
                expected as cleanup_error,
                monkeypatch.context() as fault,
                _start_live_zellij_session(session_env, config, debug=case == "debug-server") as (
                    name,
                    _,
                ),
            ):
                socket_dir = os.environ["ZELLIJ_SOCKET_DIR"]
                assert socket_dir != previous_socket_dir
                subprocess.run(
                    [
                        zellij,
                        "--session",
                        name,
                        "action",
                        "new-pane",
                        "--",
                        sys.executable,
                        "-c",
                        "import os, signal, time\nfrom pathlib import Path\n"
                        "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
                        "child = os.fork()\n"
                        "if child:\n"
                        f"    ready = Path({str(ready)!r})\n"
                        "    pending = ready.with_suffix('.tmp')\n"
                        "    pending.write_text(f'{os.getpid()} {child}')\n"
                        "    pending.rename(ready)\n"
                        f"    if {case == 'late-child'}:\n"
                        f"        while not Path({str(release)!r}).exists(): time.sleep(0.01)\n"
                        "        late = os.fork()\n"
                        "        if late:\n"
                        f"            ready = Path({str(late_ready)!r})\n"
                        "            pending = ready.with_suffix('.tmp')\n"
                        "            pending.write_text(str(late))\n"
                        "            pending.rename(ready)\n"
                        "time.sleep(120)\n",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=5,
                )
                deadline = time.monotonic() + 10
                while not ready.exists():
                    assert time.monotonic() < deadline, "pane did not start"
                    time.sleep(0.05)
                pane_pid, child_pid = map(int, ready.read_text().split())
                live = live_processes()
                # Zellij starts the pane directly; discovery must not supply the expected server PID.
                server_pid = live[pane_pid].parent
                assert server_pid > 1
                fallback = {
                    (pid, live[pid].started): name for pid in (server_pid, pane_pid, child_pid)
                }
                if require_delete:
                    # Force-delete can kill the server but report failure before its first cache write.
                    cache = Path(os.environ["XDG_CACHE_HOME"])
                    while not any(cache.rglob("session-layout.kdl")):
                        assert time.monotonic() < deadline, (
                            f"Zellij did not serialize {name} in {cache}"
                        )
                        time.sleep(0.05)
                if case == "debug-server":
                    argv = Path(f"/proc/{server_pid}/cmdline").read_bytes().split(b"\0")
                    assert b"--debug" in argv[3:]
                owned = zellij_session_processes(zellij, os.environ, {name: set()})
                if interrupt_cleanup or case in {"two-initial-ps-timeouts", "late-child"}:
                    fault.setattr(
                        subprocess,
                        "run",
                        lambda command, **kwargs: (
                            run_during_teardown if command[0] == "ps" else run
                        )(command, **kwargs),
                    )
                    fault.setattr(
                        zellij_test_teardown, "_run_teardown_command", run_during_teardown
                    )
                if interrupt_cleanup:
                    signal.signal(signal.SIGINT, prior_handler)
                if leave_survivor:
                    fault.setattr(os, "kill", kill_except_pane)
                if body_error:
                    raise body_error("interrupted test body")
            if interrupt_cleanup:
                assert sent_interrupt
                assert signal.getsignal(signal.SIGINT) is prior_handler
            if leave_survivor:
                assert f"{name}: PID {pane_pid} (" in str(cleanup_error.value)
            if case == "two-initial-ps-timeouts":
                assert initial_timeouts == 2 and deleted
            live = live_processes()
            assert {server_pid, pane_pid, child_pid} <= {pid for pid, _ in owned}
            survivors = {
                pid
                for pid, started in owned | fallback
                if pid in live and live[pid].started == started
            }
            assert survivors == ({pane_pid} if leave_survivor else set())
            if case == "late-child":
                assert deleted and len(fallback) == 4
        assert os.environ.get("ZELLIJ_SOCKET_DIR") == previous_socket_dir
        assert not os.path.exists(socket_dir)
    finally:
        if interrupt_cleanup:
            signal.signal(signal.SIGINT, original_handler)
        if owned or fallback:
            reap_owned_zellij_processes(owned | fallback)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    "install_dir", ["install workdash", "install #workdash"], ids=["space", "hash"]
)
def test_resurrected_dashboard_keeps_its_pending_permission_prompt(tmp_path, install_dir):
    from workdash import launcher
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    zellij = shutil.which("zellij")
    installed = tmp_path / install_dir
    shutil.copytree(
        Path(launcher.__file__).parent,
        installed / "workdash",
        ignore=shutil.ignore_patterns("target", "__pycache__"),
    )
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        repairs = tmp_path / "completed-repairs"
        script.write_text(
            script.read_text().replace(
                "raise SystemExit(cli.main())",
                "from workdash.launcher import Zellij\n"
                "import os\n"
                "restore = Zellij._restore_dashboard_assistant\n"
                "def record_restore(*args):\n"
                "    restore(*args)\n"
                f"    with open({str(repairs)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
                "Zellij._restore_dashboard_assistant = staticmethod(record_restore)\n"
                "raise SystemExit(cli.main())",
            )
        )
        env["PYTHONPATH"] = str(installed)
        imported = subprocess.check_output(
            [sys.executable, "-c", "from workdash import launcher; print(launcher.__file__)"],
            env=env,
            text=True,
            timeout=5,
        )
        assert Path(imported.strip()) == installed / "workdash" / "launcher.py"
        address = env["WORKDASH_HOST"]
        name = _session_name_for_address(address)
        clients = []
        client = WorkdashControlClient(address)

        def dashboard_running():
            try:
                assert client.dashboard_session(timeout=2) == name
            except WorkdashControlError as error:
                if error.code == "server_unreachable":
                    return False
                raise
            return True

        def run(*args, check=True):
            return subprocess.run(
                [zellij, *args], env=env, capture_output=True, text=True, timeout=5, check=check
            )

        def action(*args):
            return run("--session", name, "action", *args)

        def start():
            pid, fd = _start_dashboard_terminal(script, env)
            clients.append((pid, fd))
            output = b""
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                result = run("--session", name, "action", "list-clients", check=False)
                if (
                    result.stdout.startswith("CLIENT_ID")
                    and result.stdout.splitlines()[1:]
                    and dashboard_running()
                ):
                    return
                try:
                    output = (output + os.read(fd, 65536))[-2000:]
                except BlockingIOError:
                    pass
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    break
                time.sleep(0.1)
            pytest.fail(f"Workdash did not attach to {name}: {result}; PTY: {output!r}")

        def plugin_panes():
            return [
                pane
                for pane in json.loads(action("list-panes", "--json", "--all").stdout)
                if pane["is_plugin"] and not pane["plugin_url"].startswith("zellij:")
            ]

        try:
            with zellij_resurrection_stops(zellij, env, name, clients) as stop_session:
                start()
                _select_workdash_plugin_prompt(action)
                [pending] = plugin_panes()
                stop_session()
                deadline = time.monotonic() + 10
                while (
                    f"{name} [Created"
                    not in (sessions := run("list-sessions", "--no-formatting").stdout)
                    or "(EXITED" not in sessions
                    or dashboard_running()
                ):
                    assert time.monotonic() < deadline, sessions
                    time.sleep(0.1)
                [saved] = Path(env["XDG_CACHE_HOME"]).rglob("session-layout.kdl")
                assert pending["plugin_url"] in saved.read_text()

                start()
                # Restoration changes focus, so select the pending prompt only after it finishes.
                deadline = time.monotonic() + 15
                while not (
                    repairs.exists() and str(clients[-1][0]) in repairs.read_text().splitlines()
                ):
                    assert time.monotonic() < deadline, "Dashboard restoration did not finish"
                    time.sleep(0.1)
                _approve_workdash_plugin(action)
                screen = action("dump-screen").stdout
                assert "ERROR IN PLUGIN" not in screen, screen
                restored = plugin_panes()
                assert len(restored) == 1, restored
                assert restored[0]["plugin_url"] == pending["plugin_url"]
                assert restored[0]["is_suppressed"]
        finally:
            _cleanup_sessions(zellij, env, [(name, pid, fd) for pid, fd in clients])


@pytest.fixture
def exited_dashboard(tmp_path, request):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    command = tmp_path / "saved-command"
    runs = tmp_path / "command-runs"
    command.write_text(f"#!/bin/sh\ntrap '' HUP\necho $$ >> {shlex.quote(str(runs))}\nsleep 120\n")
    command.chmod(0o755)
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        repairs = tmp_path / "completed-repairs"
        script.write_text(
            script.read_text().replace(
                "raise SystemExit(cli.main())",
                "from workdash.launcher import Zellij\n"
                "import os\n"
                "restore = Zellij._restore_dashboard_assistant\n"
                "def record_restore(*args):\n"
                "    restore(*args)\n"
                f"    with open({str(repairs)!r}, 'a') as f: f.write(str(os.getpid()) + '\\n')\n"
                "Zellij._restore_dashboard_assistant = staticmethod(record_restore)\n"
                "raise SystemExit(cli.main())",
            )
        )
        address = env.pop("WORKDASH_HOST")
        name = _session_name_for_address(address)
        env.pop("ZELLIJ_CONFIG_FILE")
        env.pop("ZELLIJ_CONFIG_DIR", None)
        config = Path(env["HOME"]) / ".config/zellij/config.kdl"
        config.write_text(ZELLIJ_TEST_CONFIG + 'env { WORKDASH_TEST_SENTINEL "from-config"; }\n')
        clients = []
        client = WorkdashControlClient(address)

        def run(*args, launch_env=env):
            return subprocess.run(
                [zellij, *args], env=launch_env, capture_output=True, text=True, timeout=10
            )

        def stop_for_resurrection(*, save=True, pane_pid=None):
            stop_session(save=save, pane_pid=pane_pid)
            deadline = time.monotonic() + 15
            probe = "not queried before session exit"
            while time.monotonic() < deadline:
                sessions = run("list-sessions", "--no-formatting").stdout
                if any(
                    line.startswith(f"{name} ") and "(EXITED" in line
                    for line in sessions.splitlines()
                ):
                    try:
                        # Pane queries can fail while the old dashboard still serves HTTP.
                        probe = client.request("info", {"panes": "none"}, timeout=2)
                    except WorkdashControlError as error:
                        if error.code == "server_unreachable":
                            return
                        probe = str(error)
                time.sleep(0.1)
            pytest.fail(f"session or dashboard did not exit: {sessions}; startup info: {probe}")

        def reopen():
            clients.append(_start_dashboard_terminal(script, env, "--host", address))
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    info = client.request("info")
                    assert info["session"] == name
                    pid = clients[-1][0]
                    # A responding server precedes completion of the launcher's attach repair.
                    if len(clients) == 1 or (
                        repairs.exists() and str(pid) in repairs.read_text().splitlines()
                    ):
                        return
                except WorkdashControlError:
                    pass
                time.sleep(0.1)
            output = bytearray()
            try:
                while chunk := os.read(clients[-1][1], 65536):
                    output.extend(chunk)
            except OSError:
                pass
            pytest.fail(f"dashboard did not start at {address}; PTY: {output[-4000:]!r}")

        def attach():
            pid, fd = _start_dashboard_terminal(zellij, env, "attach", name)
            clients.append((pid, fd))
            return fd

        try:
            with zellij_resurrection_stops(zellij, env, name, clients) as stop_session:
                reopen()
                deadline = time.monotonic() + 10
                while not run("--session", name, "action", "list-clients").stdout.splitlines()[1:]:
                    assert time.monotonic() < deadline, "the first terminal did not attach"
                    time.sleep(0.1)
                panes = run("--session", name, "action", "list-panes", "--json", "--all")
                [plugin] = _workdash_plugin_panes(json.loads(panes.stdout))
                tab = run(
                    "--session", name, "action", "new-tab", "--name", "work", "--cwd", str(tmp_path)
                )
                assert tab.returncode == 0 and tab.stdout.strip().isdigit(), tab
                assert (
                    run(
                        "--session",
                        name,
                        "action",
                        "new-pane",
                        "--tab-id",
                        tab.stdout.strip(),
                        "--name",
                        "saved-command",
                        "--",
                        str(command),
                    ).returncode
                    == 0
                )
                deadline = time.monotonic() + 20
                while not (runs.exists() and runs.read_text()):
                    assert time.monotonic() < deadline, "saved command did not start"
                    time.sleep(0.1)
                saved_pid = int(runs.read_text())
                closed = run(
                    "--session", name, "action", "close-pane", "-p", f"plugin_{plugin['id']}"
                )
                assert closed.returncode == 0, closed.stderr
                assert "workdash.wasm" not in run("--session", name, "action", "dump-layout").stdout
                if getattr(request, "param", None) == "legacy-assistant":
                    panes = json.loads(
                        run("--session", name, "action", "list-panes", "--json", "--all").stdout
                    )
                    assistant = next(p for p in panes if p["title"] == "workdash assistant")
                    renamed = run(
                        "--session",
                        name,
                        "action",
                        "rename-pane",
                        "-p",
                        f"terminal_{assistant['id']}",
                        "workdash agent",
                    )
                    assert renamed.returncode == 0, renamed.stderr
                stop_for_resurrection(pane_pid=saved_pid)
                assert saved_pid in live_processes(), (
                    "the saved pane did not survive the session stop"
                )
                yield SimpleNamespace(
                    name=name,
                    address=address,
                    script=script,
                    env=env,
                    config=config,
                    run=run,
                    client=client,
                    reopen=reopen,
                    attach=attach,
                    stop=stop_for_resurrection,
                    runs=runs,
                    saved_pid=saved_pid,
                )
        finally:
            _cleanup_sessions(zellij, env, [(name, pid, fd) for pid, fd in clients])
        assert saved_pid not in live_processes(), "cleanup missed the pane from the first stop"


def test_resurrected_work_panes_and_later_tabs_survive_another_exit(
    tmp_path, monkeypatch, exited_dashboard
):
    from workdash.launcher import find_zellij_pane
    from workdash.launcher import zellij as zellij_client

    session = exited_dashboard
    name, run, runs, saved_pid = session.name, session.run, session.runs, session.saved_pid
    sockets = session.env["ZELLIJ_SOCKET_DIR"]
    recovery_config = (
        session.config.read_text().replace(
            "env {",
            f'env {{ ZELLIJ_SOCKET_DIR "{sockets}"; XDG_RUNTIME_DIR "/not-the-socket-dir";',
        )
        + "disable_session_metadata true\nserialization_interval 1\n"
    )
    for conflicting, diagnostic in (
        (
            recovery_config.replace("env {", 'env { WORKDASH_SESSION_ADDRESS "127.0.0.1";'),
            f"Remove WORKDASH_SESSION_ADDRESS from {session.config}",
        ),
        (
            recovery_config.replace(f'"{sockets}"', f'"{sockets}/."'),
            "set it in the launching terminal instead",
        ),
    ):
        session.config.write_text(conflicting)
        refused = subprocess.run(
            [session.script, "--host", session.address],
            env=session.env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert refused.returncode == 1, refused
        assert diagnostic in refused.stderr
        assert any(
            line.startswith(f"{name} ") and "(EXITED" in line
            for line in run("list-sessions", "--no-formatting").stdout.splitlines()
        )
        assert session.config.read_text() == conflicting

    def recovered_panes():
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            panes = json.loads(
                run("--session", name, "action", "list-panes", "--json", "--all").stdout
            )
            if len(_workdash_plugin_panes(panes)) == 1:
                return panes
            time.sleep(0.1)
        pytest.fail(f"Expected a single Workdash plugin after attaching: {panes!r}")

    session.config.write_text(recovery_config)
    session.reopen()
    assert session.client.request("list")["items"] == []
    panes = recovered_panes()
    assert runs.read_text().splitlines() == [str(saved_pid)]
    assert any(p["title"] == "saved-command" and p["is_held"] for p in panes)
    work = next(
        p for p in panes if p["tab_name"] == "work" and not p["is_plugin"] and not p["is_held"]
    )
    pane_id = f"terminal_{work['id']}"
    assert (
        run(
            "--session",
            name,
            "action",
            "write-chars",
            "--pane-id",
            pane_id,
            'printf "%s\\n" "$WORKDASH_HOST" "$WORKDASH_SESSION_ADDRESS" "$WORKDASH_TEST_SENTINEL" > preserved.tmp '
            "&& mv preserved.tmp preserved.txt",
        ).returncode
        == 0
    )
    assert (
        run("--session", name, "action", "send-keys", "--pane-id", pane_id, "Enter").returncode == 0
    )
    deadline = time.monotonic() + 10
    while not (tmp_path / "preserved.txt").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    assert (tmp_path / "preserved.txt").read_text().splitlines() == [
        session.address,
        session.address,
        "from-config",
    ]

    def action(*args):
        return run("--session", name, "action", *args)

    for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
        monkeypatch.setenv(key, session.env[key])
    [plugin] = _workdash_plugin_panes(panes)
    _approve_workdash_plugin(action)
    dashboard = next(p for p in panes if p["title"] == "workdash tui" and not p["is_held"])
    [client] = action("list-clients").stdout.splitlines()[1:]
    focus = client.split()[:2]
    assert focus[1] != pane_id
    moved = zellij_client.move_live_panes_to_group_tab(
        name, [pane_id], dashboard["tab_name"], context="test"
    )
    assert moved["pane_ids"] == [pane_id]
    assert (
        find_zellij_pane(zellij_client.load_zellij_panes(name), pane_id)["tab_id"]
        == dashboard["tab_id"]
    )
    assert _assert_workdash_plugin_hidden(zellij_client, name) == plugin["id"]
    [client] = action("list-clients").stdout.splitlines()[1:]
    assert client.split()[:2] == focus

    assert session.config.read_text() == recovery_config
    session.config.write_text(recovery_config.replace("from-config", "reloaded"))
    result_file = tmp_path / "new-pane-env"
    deadline = time.monotonic() + 8
    while True:
        result = run(
            "--session",
            name,
            "action",
            "new-pane",
            "--block-until-exit",
            "--close-on-exit",
            "--",
            "/bin/sh",
            "-c",
            'printf "%s\\n" "$WORKDASH_HOST" "$WORKDASH_SESSION_ADDRESS" "$WORKDASH_TEST_SENTINEL" '
            f"> {shlex.quote(str(result_file))}",
        )
        assert result.returncode == 0, result.stderr
        values = result_file.read_text().splitlines()
        if values[-1] == "reloaded":
            break
        assert time.monotonic() < deadline, f"Zellij did not reload {session.config}: {values}"
        time.sleep(0.2)
    assert values == [session.address, session.address, "reloaded"]
    assert run("--session", name, "action", "new-tab", "--name", "unsaved-work").returncode == 0
    panes = json.loads(run("--session", name, "action", "list-panes", "--json", "--all").stdout)
    assert any(p["tab_name"] == "unsaved-work" for p in panes)
    # With a one-second interval, an autosave would have time to pick up the new tab.
    time.sleep(4)
    session.stop(save=False)
    session.reopen()
    panes = recovered_panes()
    assert any(p["tab_name"] == "work" for p in panes)
    assert not any(p["tab_name"] == "unsaved-work" for p in panes)

    assert run("--session", name, "action", "new-tab", "--name", "later-work").returncode == 0
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        tabs = run("--session", name, "action", "list-tabs")
        if tabs.returncode == 0 and "later-work" in tabs.stdout:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"tab added after recovery did not go live: {tabs!r}")
    session.stop()
    session.reopen()
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        try:
            panes = json.loads(
                run("--session", name, "action", "list-panes", "--json", "--all").stdout
            )
            if any(p["tab_name"] == "later-work" for p in panes) and any(
                p["title"] == "workdash tui" and not p["is_held"] for p in panes
            ):
                break
        except json.JSONDecodeError:
            pass
        time.sleep(0.1)
    else:
        pytest.fail("tab added after recovery did not survive the next recovery")
    assert runs.read_text().splitlines() == [str(saved_pid)]
    assert any(p["title"] == "saved-command" and p["is_held"] for p in panes)
    assert any(p["tab_name"] == "work" and not p["is_plugin"] for p in panes)
    dashboard = next(p for p in panes if p["title"] == "workdash tui" and not p["is_held"])
    dashboard_id = f"terminal_{dashboard['id']}"
    assert (
        run("--session", name, "action", "write-chars", "--pane-id", dashboard_id, "q").returncode
        == 0
    )
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        screen = run("--session", name, "action", "dump-screen", "--pane-id", dashboard_id).stdout
        if "Ctrl+Q" in screen:
            break
        time.sleep(0.1)
    else:
        pytest.fail(f"dashboard did not respond to quit: {screen}")


@pytest.mark.skipif(sys.platform != "linux", reason="Linux controller-death cleanup")
@pytest.mark.parametrize("termination", ["kill", "kill-xdist", "timeout"])
def test_controller_death_reaps_zellij(request, tmp_path, monkeypatch, termination):
    # Keep the copied binary in the serial case so no worker can clean it up.
    _run_controller_probe(
        request,
        tmp_path,
        monkeypatch,
        "_hold_live_sessions",
        termination=termination,
        workers=int(termination != "kill"),
    )


@pytest.mark.skipif(sys.platform != "linux", reason="Linux controller-death cleanup")
@pytest.mark.parametrize(
    "teardown",
    ["session", "directory", "resurrection", "in-flight-directory", "in-flight-directory-timeout"],
)
def test_controller_death_during_teardown_reaps_zellij(request, tmp_path, monkeypatch, teardown):
    probe = "_hold_after_resurrection_stop" if teardown == "resurrection" else "_hold_after_delete"
    _run_controller_probe(request, tmp_path, monkeypatch, probe, teardown=teardown)


def _run_controller_probe(
    request, tmp_path, monkeypatch, probe_name, *, termination="kill", workers=0, teardown=""
):
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    probe = tmp_path / "test_probe.py"
    probe.write_text(
        "from test_zellij_server_lifecycle import (\n"
        f"    {probe_name} as test_hold,\n"
        "    exited_dashboard,\n"
        "    probe_zellij_env,\n"
        ")\n"
    )
    ready = probe.with_suffix(".json")
    run_root = probe.with_suffix(".root")
    parents = {os.getpid()}
    if hasattr(request.config, "workerinput"):
        parents.add(os.getppid())
    command = [
        sys.executable,
        "-m",
        "pytest",
        "-p",
        "conftest",
        "-n",
        str(workers),
        "--basetemp",
        str(tmp_path / "probe-tmp"),
        str(probe),
    ]
    if termination == "timeout":
        timeout = shutil.which("timeout")
        if (
            timeout is None
            or "GNU coreutils"
            not in subprocess.run(
                [timeout, "--version"], capture_output=True, text=True, timeout=5
            ).stdout
        ):
            pytest.skip("GNU timeout is not installed")
        command = [timeout, "90", *command]

    def recorded(kind):
        return {
            (pid, tuple(start) if isinstance(start, list) else start): "probe"
            for record in tmp_path.glob(f"{kind}-*.json")
            for pid, start in json.loads(record.read_text())
        }

    log_path = tmp_path / "log"
    teardown_command = {}
    with live_zellij_session(monkeypatch) as foreign, log_path.open("w") as log:
        outer_root = Path(os.environ["WORKDASH_TEST_ROOT"])
        controller = subprocess.Popen(
            command,
            cwd=Path(__file__).parents[1],
            env={
                **os.environ,
                "PYTHONPATH": "tests:site:src",
                "PYTEST_ADDOPTS": "",
                "PROBE_TERMINATION": termination,
                "PROBE_TEARDOWN": teardown,
                "PROBE_PARENTS": ",".join(map(str, parents)),
            },
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        verified = False
        try:
            deadline = time.monotonic() + 45
            while not ready.exists():
                assert controller.poll() is None and time.monotonic() < deadline, (
                    log_path.read_text()
                )
                time.sleep(0.05)
            root = Path(run_root.read_text())
            assert root.parent == Path("/tmp") and root.name.startswith("wd-z")
            assert root != outer_root
            paths = [root, *map(Path, json.loads(ready.read_text()))]
            live = live_processes()
            processes = recorded("owned")
            if teardown.startswith("in-flight-"):
                command_pid = int(probe.with_suffix(".pid").read_text())
                parent = live[command_pid].parent
                assert parent == controller.pid or live[parent].parent == controller.pid
                teardown_command[command_pid, live[command_pid].started] = "in-flight teardown"
            assert sum(pid in live and live[pid].started == start for pid, start in processes) == (
                3 if teardown in {"session", "directory", "resurrection"} else 4
            )
            pids = {
                pid
                for pid, start in processes | recorded("launcher") | teardown_command
                if pid in live and live[pid].started == start
            }
            assert all(path.exists() for path in paths)
            if termination == "kill-xdist":
                assert any(live[pid].parent == controller.pid for pid in pids), (
                    "xdist worker was not live before controller death"
                )
            if termination == "timeout":
                # Trigger GNU timeout only after the nested run has live panes.
                controller.send_signal(signal.SIGALRM)
            else:
                controller.kill()
            assert controller.wait(timeout=12) == (
                124 if termination == "timeout" else -signal.SIGKILL
            )
            if teardown == "in-flight-directory-timeout":
                # Allow scheduling slack beyond the five-second command deadline.
                deadline = time.monotonic() + 8
                while _running_pids({command_pid}):
                    assert time.monotonic() < deadline, "blocked teardown command did not exit"
                    time.sleep(0.05)
            deadline = time.monotonic() + 20
            while (remaining := [path for path in paths if path.exists()]) or _running_pids(pids):
                assert time.monotonic() < deadline, (remaining, _running_pids(pids))
                time.sleep(0.05)
            verified = True
            if teardown == "in-flight-directory":
                assert probe.with_suffix(".delete-started").exists(), (
                    "teardown command timed out before reaching the real delete"
                )
            subprocess.run(
                [zellij, "-s", foreign, "action", "list-panes"],
                check=True,
                capture_output=True,
                timeout=5,
            )
        finally:
            if not verified:
                if controller.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(controller.pid, signal.SIGKILL)
                    controller.wait(timeout=5)
                # Stop launchers first so they cannot recreate a server during cleanup.
                reap_owned_zellij_processes(recorded("launcher") | teardown_command)
                root = Path(run_root.read_text()) if run_root.exists() else None
                try:
                    if root is not None:
                        assert root.parent == Path("/tmp") and root.name.startswith("wd-z")
                        assert root != outer_root
                        for sockets in root.glob("s-*"):
                            if sockets.is_dir() and not sockets.is_symlink():
                                with suppress(FileNotFoundError):
                                    teardown_test_socket_dir(sockets)
                finally:
                    reap_owned_zellij_processes(recorded("owned"))
                if root is not None:
                    with suppress(FileNotFoundError):
                        shutil.rmtree(root)


@pytest.fixture
def probe_zellij_env(request, tmp_path):
    root = request.path.with_suffix(".root")
    root.with_suffix(".pending").write_text(os.environ["WORKDASH_TEST_ROOT"])
    root.with_suffix(".pending").replace(root)
    if hasattr(request.config, "workerinput"):
        _record_probe_processes(request, "launcher", {os.getpid()})
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    shell = tmp_path / "shell"
    shell.write_text(
        "#!/bin/sh\ntrap '' HUP\n"
        'printf "%s" "$ZELLIJ_SESSION_NAME" > "$XDG_CACHE_HOME/session"\n'
        'if [ "$PROBE_TEARDOWN" ]; then sleep 60 & first=$!; sleep 60 & second=$!; fi\n'
        'echo "$PPID $$ $first $second" > "$XDG_CACHE_HOME/pids"\necho pane-ready\n'
        'if [ "$PROBE_TEARDOWN" ]; then wait; else exec sleep 60; fi\n'
    )
    shell.chmod(0o700)
    return {"SHELL": str(shell), "TERM": "xterm-256color", "ZELLIJ_CONFIG_FILE": str(config)}


def _hold_live_sessions(request, tmp_path, monkeypatch, probe_zellij_env):
    paths = []
    servers = set()
    with _shared_zellij_env(monkeypatch), ExitStack() as stack:
        for private in (False, True):
            if private:
                if os.environ["PROBE_TERMINATION"] == "kill":
                    _install_renamed_zellij(tmp_path / "bin", monkeypatch)
                sockets = stack.enter_context(_private_socket_dir())
                cache = f"{sockets}/cache"
            else:
                sockets = os.environ["ZELLIJ_SOCKET_DIR"]
                cache = os.environ["XDG_CACHE_HOME"]
            env = {
                **os.environ,
                **probe_zellij_env,
                "ZELLIJ_SOCKET_DIR": sockets,
                "XDG_CACHE_HOME": cache,
            }
            Path(cache).mkdir(exist_ok=True)
            _start_probe_client(request, env)
            server, pane = map(int, (Path(cache) / "pids").read_text().split())
            live = live_processes()
            assert live[pane].parent == server > 1
            _record_probe_processes(request, "owned", {server, pane}, live=live)
            servers.add(server)
            paths.extend([sockets, cache])
        assert len(servers) == 2
        _hold_probe(request, paths)


def _hold_after_delete(request, tmp_path, monkeypatch, probe_zellij_env):
    teardown = os.environ["PROBE_TEARDOWN"]
    zellij = shutil.which("zellij")
    with _private_socket_dir() as sockets:
        cache = Path(sockets) / "cleanup-cache"
        cache.mkdir()
        env = {
            **os.environ,
            **probe_zellij_env,
            "ZELLIJ_SOCKET_DIR": sockets,
            "XDG_CACHE_HOME": str(cache),
        }
        run_teardown = zellij_test_teardown._run_teardown_command
        server = None
        orphans = set()

        def remember_pane():
            nonlocal server
            server, pane, *children = map(int, (cache / "pids").read_text().split())
            live = live_processes()
            assert live[pane].parent == server > 1 and len(children) == 2
            assert all(live[child].parent == pane for child in children)
            orphans.update([pane, *children])
            _record_probe_processes(request, "owned", {server} | orphans, live=live)
            subprocess.run(
                [zellij, "--session", (cache / "session").read_text(), "action", "save-session"],
                env=env,
                check=True,
                timeout=5,
            )

        def pause_after_delete(command, **kwargs):
            if teardown.startswith("in-flight-") and command[1:3] == ["delete-session", "--force"]:
                ready = request.path.with_suffix(".json")
                pending = ready.with_suffix(".pending")
                pending.write_text(json.dumps([sockets, str(cache)]))
                return run_teardown(
                    [
                        sys.executable,
                        "-c",
                        "import os, sys, time; from pathlib import Path; "
                        "pid, pending, ready, marker, delay, *command = sys.argv[1:]; "
                        "Path(pid).write_text(str(os.getpid())); os.rename(pending, ready); "
                        "time.sleep(float(delay)); Path(marker).touch(); "
                        "os.execv(command[0], command)",
                        request.path.with_suffix(".pid"),
                        pending,
                        ready,
                        request.path.with_suffix(".delete-started"),
                        "60" if teardown == "in-flight-directory-timeout" else "4",
                        *command,
                    ],
                    **kwargs,
                )
            result = run_teardown(command, **kwargs)
            if command[1:3] == ["delete-session", "--force"]:
                deadline = time.monotonic() + 5
                while server in _running_pids({server}):
                    assert time.monotonic() < deadline, "deleted session's server is still alive"
                    time.sleep(0.05)
                assert _running_pids(orphans) == orphans
                _hold_probe(request, [sockets, str(cache)])
            return result

        if teardown == "directory":
            # Reproduce /tmp aliasing without putting a longer path in the socket env.
            alias = tmp_path / "run-alias"
            alias.symlink_to(Path(sockets).parent, target_is_directory=True)
            monkeypatch.setenv("WORKDASH_TEST_ROOT", str(alias))
        client = _start_probe_client(request, env)
        remember_pane()
        with patch.object(zellij_test_teardown, "_run_teardown_command", pause_after_delete):
            if teardown == "directory" or teardown.startswith("in-flight-"):
                teardown_test_socket_dir(sockets)
            else:
                _cleanup_sessions(zellij, env, [client])


def _hold_after_resurrection_stop(request, tmp_path, probe_zellij_env):
    release = tmp_path / "release"
    late_pid = tmp_path / "late-pid"
    pending = shlex.quote(str(late_pid.with_suffix(".pending")))
    sleep = tmp_path / "sleep"
    real_sleep = shlex.quote(shutil.which("sleep"))
    sleep.write_text(
        f'#!/bin/sh\n[ "$1" = 120 ] || exec {real_sleep} "$@"\n'
        f"while [ ! -e {shlex.quote(str(release))} ]; do {real_sleep} .05; done\n"
        f"{real_sleep} 120 &\n"
        f'echo "$!" > {pending}\n'
        f"mv {pending} {shlex.quote(str(late_pid))}\n"
        "wait\n"
    )
    sleep.chmod(0o700)
    run_teardown = zellij_test_teardown._run_teardown_command

    def pause_after_stop(command, **kwargs):
        if command[1:2] != ["kill-session"]:
            return run_teardown(command, **kwargs)
        # The saved pane forks only after resurrection has recorded its snapshot.
        release.touch()
        deadline = time.monotonic() + 5
        while not late_pid.exists():
            assert time.monotonic() < deadline, "saved pane did not fork a late child"
            time.sleep(0.05)
        child = int(late_pid.read_text())
        pane = int((tmp_path / "command-runs").read_text())
        live = live_processes()
        shell = live[child].parent
        server = live[pane].parent
        assert server > 1 and live[shell].parent == pane and live[child].pgid == pane
        _record_probe_processes(request, "owned", {server, pane, shell, child}, live=live)
        result = run_teardown(command, **kwargs)
        while _running_pids({server}):
            assert time.monotonic() < deadline, "stopped session's server is still alive"
            time.sleep(0.05)
        _hold_probe(request, [kwargs["env"]["ZELLIJ_SOCKET_DIR"]])
        return result

    with patch.object(zellij_test_teardown, "_run_teardown_command", pause_after_stop):
        request.getfixturevalue("exited_dashboard")


def _start_probe_client(request, env):
    pid, fd = _start_dashboard_terminal(shutil.which("zellij"), env, "--session", "probe")
    _record_probe_processes(request, "launcher", {pid})
    _wait_for_initial_pty_output(fd, b"pane-ready", timeout=15)
    return "probe", pid, fd


def _record_probe_processes(request, kind, pids, *, live=None):
    live = live_processes() if live is None else live
    record = request.path.with_name(f"{kind}-{min(pids)}.json")
    pending = record.with_suffix(".pending")
    pending.write_text(json.dumps([(pid, live[pid].started) for pid in pids if pid in live]))
    pending.replace(record)


def _hold_probe(request, paths):
    ready = request.path.with_suffix(".ready")
    ready.write_text(json.dumps(paths))
    ready.rename(ready.with_suffix(".json"))
    # Watch only the outer harness so xdist handles its own controller's death.
    parents = set(map(int, os.environ["PROBE_PARENTS"].split(",")))
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and _running_pids(parents) == parents:
        time.sleep(0.1)


@pytest.mark.parametrize("exited_dashboard", ["legacy-assistant"], indirect=True)
def test_resurrected_legacy_assistant_is_replaced(exited_dashboard):
    session = exited_dashboard
    session.reopen()
    panes = json.loads(
        session.run("--session", session.name, "action", "list-panes", "--json", "--all").stdout
    )
    assert not any(p["title"] == "workdash agent" for p in panes), panes
    assistants = [p for p in panes if p["title"] == "workdash assistant"]
    assert len(assistants) == 1, panes
    assert not assistants[0]["is_held"], panes
