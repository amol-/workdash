"""Server-lifecycle tests that need a private Zellij server per test.

These exercise killing the Zellij server itself and EXITED-session
resurrection, so each runs against its own private socket dir instead of the
session-wide shared server used by the rest of the suite.
"""

import fcntl
import json
import os
import pty
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

from test_zellij_integration import (
    ZELLIJ_TEST_CONFIG,
    _cleanup_sessions,
    _kill_and_verify_owned_processes,
    _live_processes,
    _private_socket_dir,
    _session_name_for_address,
    _session_processes,
    _temporary_home,
)
from test_zellij_integration import (
    private_live_zellij_session as live_zellij_session,
)

pytestmark = pytest.mark.private_zellij_server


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
        bin_dir.mkdir()
        binary = bin_dir / "terminal-multiplexer"
        shutil.copy2(zellij, binary)
        link = bin_dir / "zellij"
        link.symlink_to(binary)
        monkeypatch.setenv("PATH", str(bin_dir), prepend=os.pathsep)
        zellij = str(link)
    elif case == "debug-server":
        wrapper = tmp_path / "zellij"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$#" -eq 2 ] && [ "$1" = --session ]; then set -- "$@" --debug; fi\n'
            f'exec {shlex.quote(zellij)} "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o700)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        zellij = str(wrapper)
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
            live = _live_processes()
            fallback[late_pid, live[late_pid].started] = name
            assert live[late_pid].parent == pane_pid
            assert os.getpgid(late_pid) == os.getpgid(pane_pid)
        result = run(command, **kwargs)
        if delete:
            deleted = result.returncode == 0
            if case == "late-child":
                deadline = time.monotonic() + 5
                while server_pid in (live := _live_processes()):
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
        with (
            expected as cleanup_error,
            monkeypatch.context() as fault,
            live_zellij_session(monkeypatch, config=config) as name,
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
            live = _live_processes()
            # Zellij starts the pane directly; discovery must not supply the expected server PID.
            server_pid = live[pane_pid].parent
            assert server_pid > 1
            fallback = {(pid, live[pid].started): name for pid in (server_pid, pane_pid, child_pid)}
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
            owned = _session_processes(zellij, os.environ, {name: set()})
            if interrupt_cleanup or case in {"two-initial-ps-timeouts", "late-child"}:
                fault.setattr(subprocess, "run", run_during_teardown)
            if interrupt_cleanup:
                signal.signal(signal.SIGINT, prior_handler)
            if leave_survivor:
                fault.setattr(os, "kill", kill_except_pane)
            if body_error:
                raise body_error("interrupted test body")
        assert os.environ.get("ZELLIJ_SOCKET_DIR") == previous_socket_dir
        assert not os.path.exists(socket_dir)
        if interrupt_cleanup:
            assert sent_interrupt
            assert signal.getsignal(signal.SIGINT) is prior_handler
        if leave_survivor:
            assert f"{name}: PID {pane_pid} (" in str(cleanup_error.value)
        if case == "two-initial-ps-timeouts":
            assert initial_timeouts == 2 and deleted
        live = _live_processes()
        assert {server_pid, pane_pid, child_pid} <= {pid for pid, _ in owned}
        survivors = {
            pid for pid, started in owned | fallback if pid in live and live[pid].started == started
        }
        assert survivors == ({pane_pid} if leave_survivor else set())
        if case == "late-child":
            assert deleted and len(fallback) == 4
    finally:
        if interrupt_cleanup:
            signal.signal(signal.SIGINT, original_handler)
        if owned or fallback:
            _kill_and_verify_owned_processes(owned | fallback)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_startup_resurrects_exited_session_with_work_pane(tmp_path):
    import socket

    from workdash.control import WorkdashControlClient, WorkdashControlError

    zellij = shutil.which("zellij")
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "import workdash.workdash as cli\n"
        "from workdash.config import WorkdashConfig, AgentConfig\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.load_config = lambda: WorkdashConfig(github_username='test', open_command='xdg-open', "
        "analysis_viewer={'command': 'workdash view', 'format': 'markdown', 'needs_pane': True}, "
        "agents={'agent': AgentConfig(launch='sh')}, repositories=('owner/repo',), "
        f"workdir={str(tmp_path)!r}, todo_repository='test/todos')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main())\n"
    )
    script.chmod(0o755)
    command = tmp_path / "saved-command"
    runs = tmp_path / "command-runs"
    command.write_text(f"#!/bin/sh\ntrap '' HUP\necho $$ >> {shlex.quote(str(runs))}\nsleep 120\n")
    command.chmod(0o755)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    name = _session_name_for_address(f"127.0.0.1:{port}")
    config = tmp_path / "config.kdl"
    config.write_text(
        ZELLIJ_TEST_CONFIG
        + "session_serialization false\ndisable_session_metadata true\nserialization_interval 1\n"
    )
    with _private_socket_dir() as sockets:
        env = os.environ.copy()
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
            env.pop(key, None)
        env.update(
            TERM="xterm-256color",
            HOME=_temporary_home(tmp_path),
            SHELL="/bin/sh",
            WORKDASH_HOST=f"127.0.0.1:{port}",
            ZELLIJ_SOCKET_DIR=sockets,
            ZELLIJ_CONFIG_FILE=str(config),
            XDG_CACHE_HOME=str(tmp_path / "cache"),
            XDG_DATA_HOME=str(tmp_path / "data"),
            XDG_CONFIG_HOME=str(tmp_path / "config"),
        )
        clients = []
        previously_owned = {}

        def start(command):
            pid, fd = pty.fork()
            if pid == 0:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                os.execve(command[0], command, env)
            clients.append((pid, fd))

        def run(*args):
            return subprocess.run([zellij, *args], env=env, capture_output=True, text=True)

        def stop_for_resurrection():
            previously_owned.update(
                _session_processes(zellij, env, {name: {pid for pid, _ in clients}})
            )
            assert run("kill-session", name).returncode == 0
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                sessions = run("list-sessions", "--no-formatting").stdout
                if any(
                    line.startswith(f"{name} ") and "(EXITED" in line
                    for line in sessions.splitlines()
                ):
                    return
                time.sleep(0.1)
            pytest.fail(f"session did not exit: {sessions}")

        try:
            start([str(script)])
            client = WorkdashControlClient(f"127.0.0.1:{port}")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    client.request("info")
                    break
                except WorkdashControlError:
                    time.sleep(0.1)
            else:
                pytest.fail("initial dashboard did not start")
            assert (
                run(
                    "--session", name, "action", "new-tab", "--name", "work", "--cwd", str(tmp_path)
                ).returncode
                == 0
            )
            assert (
                run(
                    "--session",
                    name,
                    "action",
                    "new-pane",
                    "--name",
                    "saved-command",
                    "--",
                    str(command),
                ).returncode
                == 0
            )
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                layouts = list((tmp_path / "cache").rglob("session-layout.kdl"))
                if (
                    runs.exists()
                    and runs.read_text()
                    and any(
                        'name="work"' in layout.read_text() and str(command) in layout.read_text()
                        for layout in layouts
                    )
                ):
                    break
                time.sleep(0.1)
            else:
                pytest.fail(f"work tab was not serialized: {layouts}")
            saved_pid = int(runs.read_text())
            stop_for_resurrection()
            assert saved_pid in _live_processes(), "the saved pane did not survive the session stop"
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    client.request("info")
                except WorkdashControlError:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("original dashboard did not stop")
            start([str(script)])
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    info = client.request("info")
                    break
                except WorkdashControlError:
                    time.sleep(0.1)
            else:
                pytest.fail("resurrected dashboard did not start")
            assert info["session"] == name
            assert client.request("list")["items"] == []
            panes = json.loads(
                run("--session", name, "action", "list-panes", "--json", "--all").stdout
            )
            assert runs.read_text().splitlines() == [str(saved_pid)]
            assert any(p["title"] == "saved-command" and p["is_held"] for p in panes)
            work = next(
                p
                for p in panes
                if p["tab_name"] == "work" and not p["is_plugin"] and not p["is_held"]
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
                    "echo preserved > preserved.txt",
                ).returncode
                == 0
            )
            assert (
                run(
                    "--session", name, "action", "send-keys", "--pane-id", pane_id, "Enter"
                ).returncode
                == 0
            )
            deadline = time.monotonic() + 10
            while not (tmp_path / "preserved.txt").exists() and time.monotonic() < deadline:
                time.sleep(0.1)
            assert (tmp_path / "preserved.txt").read_text().strip() == "preserved"
            assert (
                run("--session", name, "action", "new-tab", "--name", "later-work").returncode == 0
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                tabs = run("--session", name, "action", "list-tabs")
                if tabs.returncode == 0 and "later-work" in tabs.stdout:
                    break
                time.sleep(0.1)
            else:
                pytest.fail(f"tab added after recovery did not go live: {tabs!r}")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                layouts = {
                    layout: layout.read_text()
                    for layout in (tmp_path / "cache").rglob("session-layout.kdl")
                }
                if any('name="later-work"' in contents for contents in layouts.values()):
                    break
                time.sleep(0.1)
            else:
                pytest.fail(f"live tab was not serialized: {tabs!r}\ncached layouts: {layouts!r}")
            stop_for_resurrection()
            start([str(script)])
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    client.request("info")
                    panes = json.loads(
                        run("--session", name, "action", "list-panes", "--json", "--all").stdout
                    )
                    if any(p["tab_name"] == "later-work" for p in panes) and any(
                        p["title"] == "workdash tui" and not p["is_held"] for p in panes
                    ):
                        break
                except (WorkdashControlError, json.JSONDecodeError):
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
                run(
                    "--session", name, "action", "write-chars", "--pane-id", dashboard_id, "q"
                ).returncode
                == 0
            )
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                screen = run(
                    "--session", name, "action", "dump-screen", "--pane-id", dashboard_id
                ).stdout
                if "Ctrl+Q" in screen:
                    break
                time.sleep(0.1)
            else:
                pytest.fail(f"dashboard did not respond to quit: {screen}")
        finally:
            _cleanup_sessions(
                zellij,
                env,
                [(name, pid, fd) for pid, fd in clients],
                previously_owned=previously_owned,
            )
        assert saved_pid not in _live_processes(), "cleanup missed the pane from the first stop"
