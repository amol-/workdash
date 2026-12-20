"""Exercise Workdash pane launches against a real Zellij session."""

import errno
import fcntl
import json
import os
import pty
import re
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import termios
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext, suppress
from pathlib import Path
from typing import NamedTuple
from unittest.mock import Mock

import pytest

ZELLIJ_TEST_CONFIG = "show_setup_screen false\nshow_release_notes false\nshow_startup_tips false\n"
_SHELL_READY = "workdash-test-ready> "


def _temporary_home(tmp_path) -> str:
    """Isolate Zellij and give dashboard harnesses an existing config file."""

    config_dir = tmp_path / "home" / ".config"
    (config_dir / "zellij").mkdir(parents=True)
    (config_dir / "workdash").mkdir()
    (config_dir / "workdash" / "config.json").write_text("{}", encoding="utf-8")
    return str(tmp_path / "home")


def _cleanup_sessions(zellij, env, sessions, *, previously_owned=None):
    if not sessions:
        return
    by_name = {}
    for name, pid, fd in sessions:
        by_name.setdefault(name, set()).add(pid)
    owned = dict(previously_owned or {})
    pane_groups = {}
    interrupted = False

    def defer_interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    # Defer Ctrl+C in pytest; run cleanup commands outside its foreground group.
    previous_handler = signal.signal(signal.SIGINT, defer_interrupt)
    try:
        try:
            # Record descendants before Zellij can hang them up and orphan them.
            discovery_deadline = time.monotonic() + 1
            while True:
                try:
                    current = _session_processes(
                        zellij,
                        env,
                        by_name,
                        pane_groups=pane_groups,
                        deadline=discovery_deadline,
                        previously_owned=previously_owned,
                    )
                    break
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= discovery_deadline:
                        raise
            owned.update(current)
            # Stop startup/attach clients so they cannot launch a server during deletion.
            for (pid, _), name in current.items():
                if pid in by_name[name]:
                    with suppress(ProcessLookupError, PermissionError):
                        os.kill(pid, signal.SIGKILL)
            owned.update(
                _session_processes(
                    zellij, env, by_name, pane_groups=pane_groups, previously_owned=previously_owned
                )
            )
            for name in by_name:
                with suppress(subprocess.TimeoutExpired):
                    subprocess.run(
                        [zellij, "delete-session", "--force", name],
                        env=env,
                        capture_output=True,
                        timeout=1,
                        start_new_session=True,
                    )
            owned.update(
                _session_processes(zellij, env, by_name, previously_owned=previously_owned)
            )
        finally:
            _kill_and_verify_owned_processes(owned, pane_groups)
    finally:
        try:
            for _, pid, fd in sessions:
                with suppress(ChildProcessError):
                    os.waitpid(pid, os.WNOHANG)
                os.close(fd)
        finally:
            signal.signal(signal.SIGINT, previous_handler)
            if interrupted:
                signal.raise_signal(signal.SIGINT)


def _kill_and_verify_owned_processes(owned, pane_groups=None):
    deadline = time.monotonic() + 1
    signaled = set()
    remaining = 1
    survivors = {}
    while True:
        try:
            live = _live_processes(timeout=min(0.5, remaining))
        except subprocess.TimeoutExpired as error:
            timeout = error
        else:
            timeout = None
            # An orphan still belongs to its pane group after the leader exits.
            # A different live leader means the group ID has been reused.
            live_groups = {
                pgid: name
                for (pgid, started), name in (pane_groups or {}).items()
                if pgid not in live or live[pgid].started == started
            }
            survivors = {}
            for pid, process in live.items():
                identity = pid, process.started
                name = owned.get(identity) or live_groups.get(process.pgid)
                if name is not None:
                    survivors[identity] = f"{name}: PID {pid} ({process.command})"
            if not survivors:
                break
            for pid, started in survivors.keys() - signaled:
                with suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
                signaled.add((pid, started))
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(0.05, remaining))
            remaining = deadline - time.monotonic()
        if remaining <= 0:
            if survivors:
                raise AssertionError(
                    "Zellij cleanup left live processes: " + "; ".join(survivors.values())
                ) from timeout
            raise timeout


def _session_processes(
    zellij, env, sessions, *, pane_groups=None, deadline=None, previously_owned=None
):
    """Find the server by its private socket path, even if Workdash started it."""

    def ps_timeout():
        if deadline is None:
            return 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired("Zellij process discovery", 1)
        return min(0.3, remaining)

    live = _live_processes(timeout=ps_timeout())
    socket_dir = Path(env["ZELLIJ_SOCKET_DIR"]).resolve()
    listing = subprocess.run(
        ["ps", "-ww", "-U", str(os.getuid()), "-o", "pid=", "-o", "args="],
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=ps_timeout(),
        start_new_session=True,
    ).stdout
    candidates = set()
    for line in listing.splitlines():
        if " --server " in line and f"/{socket_dir.name}/" in line:
            pid = line.split(maxsplit=1)[0]
            if pid.isdecimal() and int(pid) in live:
                candidates.add(int(pid))

    servers = {}
    for pid in candidates:
        # Re-read candidates by PID: multiline arguments can look like rows in the bulk listing.
        if sys.platform == "linux":
            # ps can rewrite non-ASCII paths and lose argument boundaries.
            try:
                argv = Path(f"/proc/{pid}/cmdline").read_bytes().removesuffix(b"\0").split(b"\0")
            except (FileNotFoundError, ProcessLookupError, PermissionError):
                continue
            if len(argv) < 3 or argv[1] != b"--server" or not os.path.isabs(argv[0]):
                continue
            socket_arg = os.fsdecode(argv[2])
        else:
            args = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", "args="],
                capture_output=True,
                text=True,
                errors="replace",
                timeout=ps_timeout(),
                start_new_session=True,
            ).stdout.strip()
            executable, flag, socket_arg = args.partition(" --server ")
            # With flattened argv, require the known binary to reject embedded matches.
            if not flag or executable not in {os.path.abspath(zellij), os.path.realpath(zellij)}:
                continue
        socket = Path(socket_arg)
        if not socket.is_absolute() or not socket.resolve().parent.is_relative_to(socket_dir):
            continue
        name = socket.name
        if name not in sessions and sys.platform == "linux":
            # Newer Zellij names sockets by an opaque ID, but starts each server
            # with ZELLIJ_SESSION_NAME set to the name used by its client.
            with suppress(FileNotFoundError, ProcessLookupError, PermissionError):
                server_env = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
                name = next(
                    (
                        session
                        for session in sessions
                        if b"ZELLIJ_SESSION_NAME=" + os.fsencode(session) in server_env
                    ),
                    name,
                )
        if name in sessions:
            servers[name] = pid

    owned = {}
    for name, clients in sessions.items():
        roots = {pid for pid in clients if pid in live and live[pid].parent == os.getpid()}
        roots.update(
            pid
            for (pid, started), owner in (previously_owned or {}).items()
            if owner == name and pid in live and live[pid].started == started
        )
        if name in servers:
            roots.add(servers[name])
        pids = roots.copy()
        while descendants := {pid for pid, proc in live.items() if proc.parent in pids} - pids:
            pids.update(descendants)
        owned.update({(pid, live[pid].started): name for pid in pids})
        if pane_groups is not None:
            # Only follow groups led by owned descendants, not the client's or server's group.
            pane_groups.update(
                {(pid, live[pid].started): name for pid in pids - roots if live[pid].pgid == pid}
            )
    return owned


class _LiveProcess(NamedTuple):
    parent: int
    started: tuple[str, ...]
    command: str
    pgid: int


def _live_processes(*, timeout=1):
    # Start times keep snapshots taken before a mid-test kill from targeting reused PIDs.
    result = subprocess.run(
        [
            "ps",
            "-U",
            str(os.getuid()),
            "-o",
            "pid=",
            "-o",
            "ppid=",
            "-o",
            "pgid=",
            "-o",
            "stat=",
            "-o",
            "lstart=",
            "-o",
            "ucomm=",
        ],
        env={**os.environ, "LC_ALL": "C"},
        capture_output=True,
        text=True,
        errors="replace",
        check=True,
        timeout=timeout,
        start_new_session=True,
    )
    processes = {}
    for line in result.stdout.splitlines():
        fields = line.split(maxsplit=9)
        if len(fields) >= 9 and all(field.isdigit() for field in fields[:3]):
            pid, parent, pgid, state, *started = fields[:9]
            if not state.startswith("Z"):
                processes[int(pid)] = _LiveProcess(
                    int(parent), tuple(started), fields[9] if len(fields) == 10 else "", int(pgid)
                )
    return processes


def _private_socket_dir():
    # Unix socket paths have a short length limit, even when TMPDIR is long.
    return tempfile.TemporaryDirectory(prefix="wd-zellij-", dir="/tmp")


class _SharedSocketDir:
    """Handle to the one socket dir shared by the whole pytest session.

    Cleanup is a no-op: the session-scoped fixture in conftest.py owns the
    directory and reaps any leftover sessions and the server at session end.
    """

    def __init__(self, path):
        self.name = str(path)

    def __fspath__(self):
        return self.name

    def cleanup(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc_info):
        return False


def _shared_socket_dir():
    return _SharedSocketDir(os.environ["ZELLIJ_SOCKET_DIR"])


@contextmanager
def _private_zellij_env(monkeypatch):
    with _private_socket_dir() as sockets, monkeypatch.context() as env:
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
            env.delenv(key, raising=False)
        env.setenv("ZELLIJ_SOCKET_DIR", sockets)
        env.setenv("XDG_CACHE_HOME", os.path.join(sockets, "cache"))
        yield env


@contextmanager
def _shared_zellij_env(monkeypatch):
    # ZELLIJ_SOCKET_DIR already points at the shared session dir (conftest.py);
    # only the cache stays per test so tests cannot see each other's files.
    with (
        tempfile.TemporaryDirectory(prefix="wd-zcache-", dir="/tmp") as cache,
        monkeypatch.context() as env,
    ):
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
            env.delenv(key, raising=False)
        env.setenv("XDG_CACHE_HOME", cache)
        yield env


@pytest.fixture
def zellij_socket_dir(monkeypatch):
    with _shared_zellij_env(monkeypatch):
        yield


def test_zellij_cleanup_does_not_signal_pid_from_multiline_args(tmp_path, monkeypatch):
    unrelated_pid = 12345
    socket = tmp_path / "contract_version_1" / "test-session"
    env = {"ZELLIJ_SOCKET_DIR": str(tmp_path)}

    def run(command, **kwargs):
        stdout = ""
        if command[0] == "ps":
            if "ucomm=" in command:
                stdout = f"{unrelated_pid} 1 1 S Mon Jan  1 00:00:00 2024 sleep\n"
            elif "-p" in command:
                assert command[command.index("-p") + 1] == str(unrelated_pid)
                stdout = "/bin/sleep 120\n"
            else:
                stdout = (
                    "12346 pane-command multiline argument:\n"
                    f"{unrelated_pid} {sys.executable} --server {socket}\n"
                    ": end of argument\n"
                )
        return subprocess.CompletedProcess(command, 0, stdout)

    kill = Mock(side_effect=AssertionError("cleanup signaled the unrelated process"))
    monkeypatch.setattr(subprocess, "run", run)
    if sys.platform == "linux":
        monkeypatch.setattr(Path, "read_bytes", lambda path: b"/bin/sleep\x00120\0")
    monkeypatch.setattr(os, "kill", kill)
    fd = os.open(os.devnull, os.O_RDONLY)
    _cleanup_sessions("zellij", env, [(socket.name, os.getpid(), fd)])
    kill.assert_not_called()


def test_zellij_cleanup_follows_only_matching_recorded_processes(tmp_path, monkeypatch):
    session = "test-session"
    started = ("Mon", "Jan", "1", "00:00:00", "2024")
    shim, child, reused_pid, unrelated_child = range(12345, 12349)
    live = {
        shim: _LiveProcess(1, started, "shim", shim),
        child: _LiveProcess(shim, started, "child", shim),
        reused_pid: _LiveProcess(1, (*started[:-1], "2025"), "unrelated", reused_pid),
        unrelated_child: _LiveProcess(reused_pid, started, "child", reused_pid),
    }

    monkeypatch.setattr(f"{__name__}._live_processes", lambda **kwargs: live.copy())
    monkeypatch.setattr(
        subprocess, "run", lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "")
    )
    monkeypatch.setattr(os, "kill", lambda pid, sig: live.pop(pid))
    _cleanup_sessions(
        "zellij",
        {"ZELLIJ_SOCKET_DIR": str(tmp_path)},
        [(session, os.getpid(), os.open(os.devnull, os.O_RDONLY))],
        previously_owned={(shim, started): session, (reused_pid, started): session},
    )
    assert set(live) == {reused_pid, unrelated_child}


@pytest.mark.parametrize(
    "timeout_at", ["initial-discovery", "discovery", "kill", "persistent", "survivor"]
)
def test_zellij_cleanup_kills_and_verifies_recorded_pids_after_ps_timeout(
    tmp_path, monkeypatch, timeout_at
):
    pid, reused_pid = 12345, 12346
    started = ("Mon", "Jan", "1", "00:00:00", "2024")
    session = "test-session"
    deleted = discovered = matched = killed = verified = False
    elapsed = 0.0
    timeouts = []

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    def run(command, **kwargs):
        nonlocal deleted, discovered, matched, verified
        stdout = ""
        if command[0] == "zellij":
            assert command[1:] == ["delete-session", "--force", session]
            deleted = True
        elif (timeout_at == "initial-discovery" and elapsed < 1) or (
            deleted
            and (
                (timeout_at == "discovery" and not timeouts)
                or (
                    discovered
                    and (timeout_at == "persistent" or (timeout_at == "kill" and not timeouts))
                )
                or (timeout_at == "survivor" and killed)
            )
        ):
            timeout = subprocess.TimeoutExpired(command, kwargs["timeout"])
            timeouts.append(timeout)
            advance(timeout.timeout)
            raise timeout
        elif "ucomm=" in command:
            stdout = f"{reused_pid} 1 1 S Mon Jan  1 00:00:01 2024 unrelated\n"
            if killed:
                verified = True
            else:
                matched = timeout_at == "initial-discovery" or (
                    deleted and (discovered or bool(timeouts))
                )
                stdout += f"{pid} 1 1 S Mon Jan  1 00:00:00 2024 pane\n"
        elif deleted:
            discovered = True
        return subprocess.CompletedProcess(command, 0, stdout)

    def kill(target, sig):
        nonlocal killed
        assert matched
        assert (target, sig) == (pid, signal.SIGKILL)
        killed = True

    monkeypatch.setattr(time, "monotonic", lambda: elapsed)
    monkeypatch.setattr(time, "sleep", advance)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "kill", kill)
    fd = os.open(os.devnull, os.O_RDONLY)
    if timeout_at == "kill":
        expected = nullcontext()
    elif timeout_at == "survivor":
        expected = pytest.raises(AssertionError, match=rf"{session}: PID {pid} \(pane\)")
    else:
        expected = pytest.raises(subprocess.TimeoutExpired)
    with expected as error:
        _cleanup_sessions(
            "zellij",
            {"ZELLIJ_SOCKET_DIR": str(tmp_path)},
            [(session, os.getpid(), fd)],
            previously_owned={(pid, started): session, (reused_pid, started): session},
        )
    if timeout_at == "survivor":
        assert error.value.__cause__ is timeouts[-1]
        assert killed and elapsed == pytest.approx(1)
        return
    if error is not None:
        assert error.value is timeouts[-1]
    if timeout_at == "persistent":
        assert len(timeouts) > 1
        assert elapsed == pytest.approx(1)
        assert not killed and not verified
    elif timeout_at == "initial-discovery":
        assert len(timeouts) > 2
        assert sum(timeout.timeout for timeout in timeouts) == pytest.approx(1)
        assert not deleted
        assert killed and verified
    else:
        assert len(timeouts) == 1
        assert killed and verified
        if timeout_at == "kill":
            assert elapsed < 1


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_two_server_dashboards_use_their_own_real_zellij_sessions(tmp_path, zellij_socket_dir):
    import socket
    import sys

    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    zellij = shutil.which("zellij")
    pane_result = tmp_path / "pane-result.json"
    pane_error = tmp_path / "pane-error.txt"
    agent_result = tmp_path / "agent-result.json"
    pane_shell = tmp_path / "pane-shell"
    agent = tmp_path / "agent"
    for script, result in ((pane_shell, pane_result), (agent, agent_result)):
        script.write_text(
            "#!/bin/sh\n"
            + ('if [ "$1" = "-ic" ]; then exec /bin/sh "$@"; fi\n' if script == pane_shell else "")
            + f"{shlex.quote(sys.executable)} -m workdash list --json > {shlex.quote(str(result))}.tmp "
            + f"2> {shlex.quote(str(pane_error))}\n"
            + f"mv {shlex.quote(str(result))}.tmp {shlex.quote(str(result))}\n"
            + "sleep 120\n"
        )
        script.chmod(0o755)
    harness = tmp_path / "dashboard.py"
    harness.write_text(
        "import os\n"
        "from datetime import UTC, datetime\n"
        "from pathlib import Path\n"
        "import workdash.workdash as cli\n"
        "import workdash.control.httpserver.app as app\n"
        "import workdash.control.session as control\n"
        "from workdash.config import WorkdashConfig, AgentConfig\n"
        "from workdash.models import WorkItem, WorkItemKind, WorkItemType\n"
        f"os.environ['SHELL'] = {str(pane_shell)!r}\n"
        "item = WorkItem(kind=WorkItemKind.ASSIGNED_ISSUE, item_type=WorkItemType.ISSUE, "
        "repo='owner/repo', number=1, title=os.environ['ZELLIJ_SESSION_NAME'], "
        "created_at=datetime.now(UTC), updated_at=datetime.now(UTC), url='https://example.com/1')\n"
        f"control.ensure_worktree = lambda *_args, **_kwargs: {str(tmp_path)!r}\n"
        "control.get_merge_base = lambda *_args, **_kwargs: None\n"
        f"app.SERVER_LOG_PATH = Path({str(tmp_path / 'workdash.log')!r})\n"
        "from workdash.github_client import GitHubClient\n"
        "GitHubClient.linked_authored_open_pull_request_context = lambda *_args, **_kwargs: None\n"
        "GitHubClient.fetch_launch_context = lambda *_args, **_kwargs: {}\n"
        "control.prepare_launch_agent_prompt = lambda *_args, **_kwargs: 'test prompt'\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.load_config = lambda: WorkdashConfig(github_username='test', open_command='xdg-open', "
        "analysis_viewer={'command': 'workdash view', 'format': 'markdown', 'needs_pane': True}, "
        f"agents={{'agent': AgentConfig(launch={shlex.quote(str(agent))!r})}}, conversational_agent='agent', repositories=('owner/repo',), "
        f"workdir={str(tmp_path)!r}, todo_repository='test/todos')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([item], {})\n"
        "raise SystemExit(cli.main([]))\n"
    )
    shell = tmp_path / "dashboard-shell"
    shell.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(harness))}\n")
    shell.chmod(0o755)
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    sessions = []
    ports = []
    zellij_env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        zellij_env.pop(key, None)
    zellij_env.update(
        TERM="xterm-256color",
        HOME=_temporary_home(tmp_path),
        ZELLIJ_CONFIG_FILE=str(config),
        SHELL=str(shell),
    )
    try:
        for prefix in ("workdash-test", "demo-test"):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            assert port not in ports
            ports.append(port)
            name = f"{prefix}-{uuid.uuid4().hex[:8]}"
            env = {**zellij_env, "WORKDASH_HOST": f"127.0.0.1:{port}"}
            pid, fd = pty.fork()
            if pid == 0:
                fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                os.execve(zellij, [zellij, "--session", name], env)
            sessions.append((name, pid, fd))
            client = WorkdashControlClient(f"127.0.0.1:{port}")
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                try:
                    result = client.request("info")
                    break
                except WorkdashControlError:
                    time.sleep(0.1)
            else:
                os.set_blocking(fd, False)
                try:
                    screen = os.read(fd, 65536).decode(errors="replace")
                except BlockingIOError:
                    screen = ""
                pytest.fail(f"server {name} did not start: {screen}")
            assert result["session"] == name
        for port, (name, _, _) in zip(ports, sessions):
            client = WorkdashControlClient(f"127.0.0.1:{port}")
            assert client.request("info")["session"] == name
            assert client.request("list")["items"][0]["title"] == name
        result = WorkdashControlClient(f"127.0.0.1:{ports[1]}").request(
            "terminal", {"target": "owner/repo#ISSUE-1"}
        )
        assert result["session"] == sessions[1][0]
        deadline = time.monotonic() + 15
        while not pane_result.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pane_result.exists(), (
            pane_error.read_text() if pane_error.exists() else "pane did not run"
        )
        assert json.loads(pane_result.read_text())["items"][0]["title"] == sessions[1][0]
        result = WorkdashControlClient(f"127.0.0.1:{ports[1]}").request(
            "code", {"target": "owner/repo#ISSUE-1"}
        )
        assert result["session"] == sessions[1][0]
        deadline = time.monotonic() + 15
        while not agent_result.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert agent_result.exists(), (
            pane_error.read_text() if pane_error.exists() else "agent did not run"
        )
        assert json.loads(agent_result.read_text())["items"][0]["title"] == sessions[1][0]
    finally:
        _cleanup_sessions(zellij, zellij_env, sessions)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_launch_pane_and_wait_blocks_until_the_pane_command_exits_in_its_group_tab(
    tmp_path, zellij_socket_dir
):
    import threading

    from workdash.launcher import zellij as zellij_client

    zellij = shutil.which("zellij")
    name = f"workdash-wait-{uuid.uuid4().hex[:8]}"
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    config = tmp_path / "zellij.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    env["ZELLIJ_CONFIG_FILE"] = str(config)
    env.update(TERM="xterm-256color", SHELL="/bin/sh", PS1=_SHELL_READY)
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)
    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)

        reported = []

        def wait_for(command, group, pane_callback=None):
            path = tmp_path / uuid.uuid4().hex
            path.mkdir()
            zellij_client.launch_pane_and_wait(
                str(path),
                ["/bin/sh", "-c", command],
                context="test",
                work_action="review",
                zellij_session=name,
                group=group,
                pane_callback=pane_callback,
            )
            return path

        # The call returns only once the pane command has run to completion.
        ran = wait_for("echo ran > ran.txt", None)
        assert (ran / "ran.txt").read_text().strip() == "ran"

        # The pane closes on exit, so the tab is inspected while the pane still runs.
        release = tmp_path / "release"
        grouped = []
        thread = threading.Thread(
            target=lambda: grouped.append(
                wait_for(
                    f"while [ ! -e {release} ]; do sleep 0.05; done; echo grouped > grouped.txt",
                    "project",
                    reported.append,
                )
            )
        )
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                tabs = {
                    pane.get("tab_name")
                    for pane in zellij_client.load_zellij_panes(name)
                    if not pane.get("is_plugin")
                }
                if "project" in tabs and reported:
                    break
                time.sleep(0.1)
            else:
                pytest.fail("the grouped pane did not open in its tab")
            panes = zellij_client.load_zellij_panes(name)
            assert any(f"terminal_{pane['id']}" == reported[0] for pane in panes)
        finally:
            release.touch()
            thread.join(20)
        assert reported[-1] is None
        assert not thread.is_alive()
        assert (grouped[0] / "grouped.txt").read_text().strip() == "grouped"
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])


def _zellij_version(zellij: str) -> tuple[int, int, int] | None:
    version = subprocess.run(
        [zellij, "--version"], capture_output=True, text=True, check=True
    ).stdout
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())


def _require_zellij_move_test_support(zellij: str) -> None:
    version = _zellij_version(zellij)
    assert version is not None, "expected zellij --version output to include X.Y.Z"
    assert version >= (0, 46, 1), f"expected zellij >= 0.46.1 for move tests, got {version!r}"


def _wait_for_initial_pty_output(fd, marker, *, timeout):
    # A socket can appear before Zellij can handle actions from other clients.
    deadline = time.monotonic() + timeout
    output = bytearray()
    while (remaining := deadline - time.monotonic()) > 0:
        if not select.select([fd], [], [], remaining)[0]:
            break
        try:
            output.extend(os.read(fd, 65536))
        except BlockingIOError:
            continue
        except OSError:
            break
        if marker in output:
            return
    pytest.fail(f"Zellij did not render {marker!r}; PTY: {output[-4000:]!r}")


@contextmanager
def _start_live_zellij_session(session_env, config, *, width=120):
    """Start one uniquely-named session in the given Zellij env and clean it up.

    Cleanup deletes only this session and its owned pane processes; it never
    touches other sessions sharing the socket dir.
    """
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    session_env.setenv("SHELL", "/bin/sh")
    session_env.setenv("PS1", _SHELL_READY)
    if config is None:
        config = Path(os.environ["XDG_CACHE_HOME"]) / "config.kdl"
        config.parent.mkdir(exist_ok=True)
        config.write_text(ZELLIJ_TEST_CONFIG)
    session_env.setenv("ZELLIJ_CONFIG_FILE", str(config))
    env = {**os.environ, "TERM": "xterm-256color"}
    name = f"workdash-pane-test-{uuid.uuid4().hex[:8]}"
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, width, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)
    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        yield name
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])


@contextmanager
def live_zellij_session(monkeypatch, *, config=None):
    """A uniquely-named session on the shared per-session Zellij server."""
    with _shared_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config) as name:
            yield name


@contextmanager
def private_live_zellij_session(monkeypatch, *, config=None, width=120):
    """A uniquely-named session on a private per-test Zellij server."""
    with _private_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config, width=width) as name:
            yield name


@pytest.mark.private_zellij_server
def test_branchdiff_cleans_up_gh_on_quit_during_refresh(tmp_path, quit_branchdiff_in_zellij):
    repo = tmp_path / "repo"
    repo.mkdir()
    for args in (
        ["init", "-q", "-b", "main"],
        [
            "-c",
            "user.name=Dev",
            "-c",
            "user.email=dev@example.com",
            "commit",
            "-qm",
            "Base",
            "--allow-empty",
        ],
        ["switch", "-qc", "feature"],
        ["remote", "add", "origin", "https://github.com/contributor/repo.git"],
    ):
        subprocess.run(["git", *args], cwd=repo, check=True)
    (repo / "renderer.txt").write_text("new renderer\n")
    fullscreen, restored = quit_branchdiff_in_zellij(repo, refresh=True)
    assert fullscreen and restored


@pytest.mark.parametrize("tab_name", ["epic", "-foo"])
def test_grouped_agent_launches_in_new_and_existing_tabs(tmp_path, monkeypatch, tab_name):
    from workdash.agent_execution import executor
    from workdash.launcher import zellij as zellij_client

    with live_zellij_session(monkeypatch) as name:
        for repo, group in [("first", tab_name), ("second", tab_name), ("third", None)]:
            path = tmp_path / repo
            path.mkdir()
            launch = executor.launch(
                str(path), "hello", ["/bin/sh", "-c", "sleep 120"], zellij_session=name, group=group
            )
            panes = zellij_client.load_zellij_panes(name)
            pane = next(
                p
                for p in panes
                if p.get("id") == int(launch.pane_id.removeprefix("terminal_"))
                and not p.get("is_plugin")
            )
            if group:
                assert pane["tab_name"] == group
            else:
                assert pane["tab_name"] != tab_name
        assert len({p["tab_id"] for p in panes if p.get("tab_name") == tab_name}) == 1


def _wait_for_plugin_permission_prompt(action) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        screen = action("dump-screen", check=False).stdout.lower()
        if "permission" in screen and "plugin" in screen:
            return
        time.sleep(0.1)
    pytest.fail("Zellij did not show the first-use plugin permission prompt")


def _workdash_move_plugin_panes(panes: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        pane
        for pane in panes
        if pane.get("is_plugin") and pane.get("title") == "workdash-move-panes"
    ]


def _assert_move_plugin_cleanup(zellij_client, session: str) -> None:
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        panes = zellij_client.load_zellij_panes(session)
        if not _workdash_move_plugin_panes(panes):
            return
        time.sleep(0.1)
    panes = zellij_client.load_zellij_panes(session)
    assert not _workdash_move_plugin_panes(panes)


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("preexisting_tab", [False, True], ids=["new-tab", "existing-tab"])
def test_move_live_panes_to_group_tab_keeps_the_pane_processes_running(
    tmp_path, monkeypatch, preexisting_tab
):
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        permissions = Path(os.environ["XDG_CACHE_HOME"]) / "zellij" / "permissions.kdl"
        permissions.unlink(missing_ok=True)
        if preexisting_tab:
            action("new-tab", "--name=project", "--no-focus")

        launches = []
        for index in (1, 2):
            stop = tmp_path / f"stop_{index}"
            pid_file = tmp_path / f"pid_{index}"
            launch = zellij_client.launch_pane(
                str(tmp_path),
                [
                    "/bin/sh",
                    "-c",
                    f"echo $$ > {pid_file}; while [ ! -e {stop} ]; do sleep 0.1; done",
                ],
                context="test",
                work_action="terminal",
                zellij_session=name,
                group=None,
            )
            launches.append((launch, stop, pid_file))

        deadline = time.monotonic() + 15
        while (
            any(
                not pid_file.exists() or not pid_file.read_text().strip()
                for _, _, pid_file in launches
            )
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
        assert all(
            pid_file.exists() and pid_file.read_text().strip() for _, _, pid_file in launches
        )
        pids = [int(pid_file.read_text().strip()) for _, _, pid_file in launches]

        outcome: dict[str, object] = {}

        def move():
            try:
                outcome["result"] = zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id for launch, _, _ in launches],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=move)
        thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("write-chars", "y")
        thread.join(timeout=20)

        assert not thread.is_alive()
        assert "error" not in outcome
        moved = outcome["result"]
        assert isinstance(moved, dict)
        assert moved["tab_name"] == "project"
        panes = zellij_client.load_zellij_panes(name)
        for launch, _, _ in launches:
            pane = next(
                pane
                for pane in panes
                if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
                and not pane.get("is_plugin")
            )
            assert pane["tab_name"] == "project"
        for pid in pids:
            os.kill(pid, 0)
        _assert_move_plugin_cleanup(zellij_client, name)
        for _, stop, _ in launches:
            stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_retry_after_refusal_can_be_approved(tmp_path, monkeypatch):
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        first_outcome: dict[str, object] = {}

        def refuse_once():
            try:
                zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                first_outcome["error"] = error

        first_thread = threading.Thread(target=refuse_once)
        first_thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("write-chars", "n")
        first_thread.join(timeout=20)

        assert not first_thread.is_alive()
        first_error = first_outcome.get("error")
        assert isinstance(first_error, RuntimeError)
        assert "permission was refused" in str(first_error)

        panes = zellij_client.load_zellij_panes(name)
        original = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert original["tab_name"] != "project"
        _assert_move_plugin_cleanup(zellij_client, name)

        second_outcome: dict[str, object] = {}

        def approve_retry():
            try:
                second_outcome["result"] = zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                second_outcome["error"] = error

        second_thread = threading.Thread(target=approve_retry)
        second_thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("write-chars", "y")
        second_thread.join(timeout=20)

        assert not second_thread.is_alive()
        assert "error" not in second_outcome
        moved = second_outcome["result"]
        assert isinstance(moved, dict)
        assert moved["tab_name"] == "project"
        panes = zellij_client.load_zellij_panes(name)
        moved_pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert moved_pane["tab_name"] == "project"
        _assert_move_plugin_cleanup(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_reports_failed_move_after_permission_approval(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        permissions = Path(os.environ["XDG_CACHE_HOME"]) / "zellij" / "permissions.kdl"
        permissions.unlink(missing_ok=True)
        action("new-tab", "--name=project", "--no-focus")

        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        target_tab_id = next(
            int(pane["tab_id"])
            for pane in zellij_client.load_zellij_panes(name)
            if pane.get("tab_name") == "project" and not pane.get("is_plugin")
        )
        monkeypatch.setattr(launcher_module, "_MOVE_PANES_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

        outcome: dict[str, object] = {}

        def move():
            try:
                zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=move)
        thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("close-tab-by-id", str(target_tab_id))
        action("write-chars", "y")
        thread.join(timeout=20)

        assert not thread.is_alive()
        error = outcome.get("error")
        assert isinstance(error, RuntimeError)
        assert "target tab 'project' no longer exists" in str(error)

        panes = zellij_client.load_zellij_panes(name)
        pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert pane["tab_name"] != "project"
        _assert_move_plugin_cleanup(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_after_tab_closure_refuses_diverged_target(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        monkeypatch.setattr(launcher_module, "_MOVE_PANES_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

        permissions = Path(os.environ["XDG_CACHE_HOME"]) / "zellij" / "permissions.kdl"
        permissions.unlink(missing_ok=True)

        action("new-tab", "--name=to-close", "--no-focus")
        action("new-tab", "--name=project", "--no-focus")

        panes = zellij_client.load_zellij_panes(name)
        to_close_tab_id = next(
            int(pane["tab_id"])
            for pane in panes
            if pane.get("tab_name") == "to-close" and not pane.get("is_plugin")
        )

        action("close-tab-by-id", str(to_close_tab_id))

        project_tab = next(
            pane
            for pane in zellij_client.load_zellij_panes(name)
            if pane.get("tab_name") == "project" and not pane.get("is_plugin")
        )
        assert int(project_tab["tab_id"]) != int(project_tab["tab_position"])

        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        outcome: dict[str, object] = {}

        def move():
            try:
                outcome["result"] = zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=move)
        thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("write-chars", "y")
        thread.join(timeout=20)

        assert not thread.is_alive()
        assert "result" not in outcome
        assert "tab ID differs from its position" in str(outcome.get("error"))

        panes = zellij_client.load_zellij_panes(name)
        moved_pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert moved_pane["tab_name"] not in {"project", "wrong-target"}
        _assert_move_plugin_cleanup(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_tab_changes_while_waiting_refuses_diverged_target(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        monkeypatch.setattr(launcher_module, "_MOVE_PANES_TIMEOUT_SECONDS", 1.0)
        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

        permissions = Path(os.environ["XDG_CACHE_HOME"]) / "zellij" / "permissions.kdl"
        permissions.unlink(missing_ok=True)

        action("new-tab", "--name=to-close-1", "--no-focus")
        action("new-tab", "--name=to-close-2", "--no-focus")
        action("new-tab", "--name=to-close-3", "--no-focus")
        action("new-tab", "--name=project", "--no-focus")
        action("new-tab", "--name=wrong-target", "--no-focus")
        action("new-tab", "--name=buffer", "--no-focus")

        tab_ids_to_close = [
            int(pane["tab_id"])
            for pane in zellij_client.load_zellij_panes(name)
            if pane.get("tab_name") in {"to-close-1", "to-close-2", "to-close-3"}
            and not pane.get("is_plugin")
        ]

        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        outcome: dict[str, object] = {}

        def move():
            try:
                outcome["result"] = zellij_client.move_live_panes_to_group_tab(
                    name,
                    [launch.pane_id],
                    "project",
                    context="test",
                )
            except Exception as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=move)
        thread.start()
        _wait_for_plugin_permission_prompt(action)
        for tab_id in tab_ids_to_close:
            action("close-tab-by-id", str(tab_id))
        action("write-chars", "y")
        thread.join(timeout=20)

        assert not thread.is_alive()
        assert "result" not in outcome
        assert "tab ID differs from its position" in str(outcome.get("error"))

        panes = zellij_client.load_zellij_panes(name)
        moved_pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert moved_pane["tab_name"] not in {"project", "wrong-target"}
        _assert_move_plugin_cleanup(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_pending_permission_requires_retry(tmp_path, monkeypatch):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        permissions = Path(os.environ["XDG_CACHE_HOME"]) / "zellij" / "permissions.kdl"
        permissions.unlink(missing_ok=True)

        stop = tmp_path / "stop"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["/bin/sh", "-c", f"while [ ! -e {stop} ]; do sleep 0.1; done"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        monkeypatch.setattr(launcher_module, "_MOVE_PANES_TIMEOUT_SECONDS", 0.6)
        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

        with pytest.raises(
            RuntimeError,
            match="retry and respond to the new plugin permission prompt",
        ):
            zellij_client.move_live_panes_to_group_tab(
                name,
                [launch.pane_id],
                "project",
                context="test",
            )

        panes = zellij_client.load_zellij_panes(name)
        original = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert original["tab_name"] != "project"
        _assert_move_plugin_cleanup(zellij_client, name)
        stop.touch()


def _session_name_for_address(address):
    return f"workdash-{address.rsplit(':', maxsplit=1)[1]}"


def dashboard_address_recovery(tmp_path, sockets):
    script, env = _dashboard_startup_environment(tmp_path, sockets)
    original_address = env["WORKDASH_HOST"]
    original_session = _session_name_for_address(original_address)
    sessions = []

    def start(terminal_env, *args):
        pid, fd = _start_dashboard_terminal(script, terminal_env, *args)
        sessions.append((_session_name_for_address(terminal_env["WORKDASH_HOST"]), pid, fd))
        return fd

    def info(address):
        return subprocess.run(
            [script, "info", "--host", address], env=env, capture_output=True, text=True, timeout=5
        )

    def wait_for_dashboard(session, address, fd):
        deadline = time.monotonic() + 15
        while True:
            result = info(address)
            if result.returncode == 0 and f"Session: {session}" in result.stdout.splitlines():
                return
            if time.monotonic() >= deadline:
                pytest.fail(f"Dashboard {session} did not start: {result.stdout}{result.stderr}")
            if select.select([fd], [], [], 0.1)[0]:
                os.read(fd, 65536)

    def conflict_with_host_flag():
        requested_address = _free_dashboard_address()
        return requested_address, subprocess.run(
            [script, "--host", requested_address],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

    def conflict_with_same_port(*, inside_pane_id=None):
        requested_address = f"127.0.0.2:{original_address.rsplit(':', 1)[1]}"
        terminal_env = env.copy()
        command = [script]
        if inside_pane_id is not None:
            terminal_env.update(
                ZELLIJ="1",
                ZELLIJ_SESSION_NAME=original_session,
                ZELLIJ_PANE_ID=str(inside_pane_id),
                WORKDASH_HOST=requested_address,
            )
        else:
            terminal_env.pop("WORKDASH_HOST")
            command.extend(["--host", requested_address])
        result = subprocess.run(
            command,
            env=terminal_env,
            capture_output=True,
            text=True,
            timeout=10,
        )
        return requested_address, result, info(original_address)

    def action(*args):
        return subprocess.run(
            [shutil.which("zellij"), "--session", original_session, "action", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout

    def terminal_panes():
        return {
            p["id"]: p["title"]
            for p in json.loads(action("list-panes", "--json", "--all"))
            if not p["is_plugin"]
        }

    def quit_dashboard():
        panes = terminal_panes()
        dashboard = next(pane for pane, title in panes.items() if title == "workdash tui")
        assert len(panes) == 2, panes
        action("write-chars", "--pane-id", f"terminal_{dashboard}", "q")
        deadline = time.monotonic() + 15
        while info(original_address).returncode == 0:
            if time.monotonic() >= deadline:
                pytest.fail("Dashboard did not quit after pressing q")
            time.sleep(0.1)

        before_retry = terminal_panes()
        assert before_retry.keys() == panes.keys()
        return dashboard, before_retry

    def retry_same_port_after_quit(*, inside=False):
        dashboard, before_retry = quit_dashboard()
        # Retry from the sibling pane so an accidental rename changes its title.
        pane_id = next(pane for pane in before_retry if pane != dashboard) if inside else None
        requested_address, refusal, original = conflict_with_same_port(inside_pane_id=pane_id)
        return requested_address, refusal, original, before_retry, terminal_panes()

    def quit_legacy_dashboard():
        dashboard, before = quit_dashboard()
        (Path(env["HOME"]) / ".config/workdash/sessions" / f"{original_session}.json").unlink()
        return dashboard, before

    def reopen_from_dashboard_shell(dashboard):
        pane = f"terminal_{dashboard}"
        action("write-chars", "--pane-id", pane, "workdash")
        action("send-keys", "--pane-id", pane, "Enter")

    def verify_reopened_dashboard_shell(before):
        wait_for_dashboard(original_session, original_address, sessions[0][2])
        assert terminal_panes() == before

    def start_second_on_free_address():
        address = _free_dashboard_address()
        return address, start({**env, "WORKDASH_HOST": address})

    def verify_both_dashboards(second):
        address, fd = second
        wait_for_dashboard(_session_name_for_address(address), address, fd)
        result = info(original_address)
        assert result.returncode == 0, result.stderr
        assert f"Session: {original_session}" in result.stdout.splitlines()

    try:
        wait_for_dashboard(original_session, original_address, start(env))
        yield {
            "original_address": original_address,
            "session": original_session,
            "terminal_panes": terminal_panes,
            "quit_legacy_dashboard": quit_legacy_dashboard,
            "reopen_from_dashboard_shell": reopen_from_dashboard_shell,
            "verify_reopened_dashboard_shell": verify_reopened_dashboard_shell,
            "conflict_with_host_flag": conflict_with_host_flag,
            "conflict_with_same_port": conflict_with_same_port,
            "retry_same_port_after_quit": retry_same_port_after_quit,
            "start_second_on_free_address": start_second_on_free_address,
            "verify_both_dashboards": verify_both_dashboards,
        }
    finally:
        _cleanup_sessions(shutil.which("zellij"), env, sessions)


def _dashboard_startup_environment(tmp_path, sockets):
    agent = tmp_path / "agent"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"with open({str(tmp_path / 'agent-host')!r}, 'w') as f:\n"
        "    f.write(os.getenv('WORKDASH_HOST', '<unset>'))\n"
        f"with open({str(tmp_path / 'agent-launches')!r}, 'a') as f:\n"
        "    f.write(os.getcwd() + '\u005cn' + sys.argv[1] + '\u005cn')\n"
        f"print({_SHELL_READY!r}, flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('Received: ' + line.strip(), flush=True)\n"
    )
    agent.chmod(0o755)
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "import workdash.workdash as cli\n"
        "from workdash.config import WorkdashConfig, AgentConfig\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.load_config = lambda: WorkdashConfig(github_username='test', open_command='xdg-open', "
        "analysis_viewer={'command': 'workdash view', 'format': 'markdown', 'needs_pane': True}, "
        f"agents={{'first': AgentConfig(launch='wrong-agent'), 'second': AgentConfig(launch={str(agent)!r})}}, conversational_agent='second', "
        f"repositories=('owner/repo',), workdir={str(tmp_path)!r}, todo_repository='test/todos')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main())\n"
    )
    script.chmod(0o755)
    env = os.environ.copy()
    env["WORKDASH_HOST"] = _free_dashboard_address()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    config = tmp_path / "zellij.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    env.update(
        TERM="xterm-256color",
        HOME=_temporary_home(tmp_path),
        SHELL="/bin/sh",
        PS1=_SHELL_READY,
        PATH=f"{tmp_path}:{env['PATH']}",
        ZELLIJ_SOCKET_DIR=sockets,
        ZELLIJ_CONFIG_FILE=str(config),
        XDG_CACHE_HOME=str(tmp_path / "cache"),
        XDG_DATA_HOME=str(tmp_path / "data"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
    )
    return script, env


def _free_dashboard_address():
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"127.0.0.1:{probe.getsockname()[1]}"


def _start_dashboard_terminal(script, env, *args):
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(str(script), [str(script), *args], env)
    os.set_blocking(fd, False)
    return pid, fd


def dashboard_restart(tmp_path, sockets, *, host_flag=False, quit_on_close=False):
    zellij = shutil.which("zellij")
    script, env = _dashboard_startup_environment(tmp_path, sockets)
    if quit_on_close:
        Path(env["ZELLIJ_CONFIG_FILE"]).write_text(ZELLIJ_TEST_CONFIG + 'on_force_close "quit"\n')
    address = env["WORKDASH_HOST"]
    name = _session_name_for_address(address)
    clients = []

    def start(*args):
        launch_env = env.copy()
        if host_flag:
            args = ("--host", launch_env.pop("WORKDASH_HOST"), *args)
        clients.append(_start_dashboard_terminal(script, launch_env, *args))

    def action(*args, check=True):
        return subprocess.run(
            [zellij, "--session", name, "action", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=check,
        ).stdout

    def pane_response():
        return action("list-panes", "--json", "--all", check=False)

    def terminal_panes(response):
        try:
            panes = json.loads(response)
        except json.JSONDecodeError:
            return []
        return [p for p in panes if not p["is_plugin"]] if isinstance(panes, list) else []

    def wait_for(read, matches, description):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                result = read()
            except subprocess.TimeoutExpired as error:
                result = error
            else:
                if matches(result):
                    return result
            for _, fd in clients:
                if select.select([fd], [], [], 0)[0]:
                    try:
                        os.read(fd, 65536)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
            time.sleep(0.1)
        pytest.fail(f"{name}: {description}; last result: {result!r}")

    def screen(pane):
        return action("dump-screen", "--pane-id", pane, check=False)

    def type_in(pane, text, *, enter=False):
        action("write-chars", "--pane-id", pane, text)
        if enter:
            action("send-keys", "--pane-id", pane, "Enter")

    def dashboard_pane(option):
        response = wait_for(
            pane_response,
            lambda text: any(option in str(p.get("pane_command")) for p in terminal_panes(text)),
            f"dashboard with {option} did not start",
        )
        panes = terminal_panes(response)
        return next(p for p in panes if option in str(p.get("pane_command"))), panes

    def filter_open(text):
        # Under load the dialog can paint only its border; the dashboard screen itself
        # has no box-drawing characters, so the border means the dialog is open.
        return "Filter items by type" in text or "parser" in text or "└──" in text

    def filter_items(pane):
        wait_for(
            lambda: screen(pane), lambda text: "Loaded 0 item(s)." in text, "dashboard not ready"
        )
        # Interact only with a focused pane, like an attached client would.
        action("focus-pane-id", pane)
        # Retype until the search dialog is on screen: a keystroke can be lost while the
        # TUI is still starting under load.
        deadline = time.monotonic() + 15
        while not filter_open(screen(pane)):
            if time.monotonic() >= deadline:
                pytest.fail(f"dashboard did not open the filter; last result: {screen(pane)!r}")
            type_in(pane, "/")
            time.sleep(0.5)
        action("send-keys", "--pane-id", pane, "Enter")
        wait_for(
            lambda: screen(pane),
            lambda text: not filter_open(text),
            "dashboard did not close the filter",
        )

    def launch_dashboard():
        start()
        dashboard, panes = dashboard_pane("--persistent-pane")
        shell = next(p for p in panes if p["tab_name"] == dashboard["tab_name"] and p != dashboard)
        wait_for(
            lambda: screen(f"terminal_{shell['id']}"),
            lambda text: _SHELL_READY.rstrip() in text,
            "agent pane not ready",
        )
        return f"terminal_{dashboard['id']}", f"terminal_{shell['id']}"

    def launch_legacy_dashboard():
        layout = tmp_path / "legacy.kdl"
        layout.write_text(
            f'session_name "{name}"\nlayout {{\n tab name="dashboard" {{\n'
            f'  pane name="workdash tui" command="{script}" {{ args "--persistent-pane"; }}\n'
            '  pane command="/bin/sh"\n }\n}\n'
        )
        legacy = tmp_path / "legacy"
        legacy.write_text(f'#!/bin/sh\nexec "{zellij}" --layout "{layout}"\n')
        legacy.chmod(0o755)
        clients.append(_start_dashboard_terminal(legacy, env))
        dashboard, panes = dashboard_pane("--persistent-pane")
        shell = next(p for p in panes if p["tab_name"] == dashboard["tab_name"] and p != dashboard)
        wait_for(
            lambda: screen(f"terminal_{shell['id']}"),
            lambda text: _SHELL_READY.rstrip() in text,
            "sibling shell not ready",
        )
        wait_for(
            lambda: screen(f"terminal_{dashboard['id']}"),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        return f"terminal_{dashboard['id']}", f"terminal_{shell['id']}"

    def verify_legacy_layout(panes):
        response = wait_for(pane_response, terminal_panes, "could not list panes")
        assert {f"terminal_{p['id']}" for p in terminal_panes(response)} == set(panes)
        assert not (tmp_path / "agent-launches").exists()

    def verify_dashboard_and_agent(panes):
        dashboard, shell = panes
        filter_items(dashboard)
        type_in(shell, "work-in-progress")
        wait_for(
            lambda: screen(shell),
            lambda text: "work-in-progress" in text,
            "agent pane did not show the draft",
        )

    def verify_dashboard_and_shell(panes):
        dashboard, shell = panes
        filter_items(dashboard)
        type_in(shell, "draft=work-in-progress; echo SHELL_READY", enter=True)
        wait_for(
            lambda: screen(shell),
            lambda text: "SHELL_READY" in text.splitlines(),
            "sibling shell did not accept work",
        )

    def refresh_from_shell(panes):
        _, shell = panes
        type_in(shell, "workdash --refresh", enter=True)

    def verify_original_dashboard(panes):
        dashboard, shell = panes
        wait_for(
            lambda: screen(shell),
            lambda text: "new options are ignored" in text,
            "sibling invocation did not report the running dashboard",
        )
        response = wait_for(pane_response, terminal_panes, "could not list terminal panes")
        assert {f"terminal_{p['id']}" for p in terminal_panes(response)} == set(panes)
        wait_for(
            lambda: screen(dashboard),
            lambda text: "(q)uit" in text,
            "original dashboard is not running",
        )

    def reopen_dashboard(panes):
        dashboard, shell = panes
        type_in(dashboard, "q")
        wait_for(
            lambda: screen(dashboard),
            lambda text: "Ctrl+Q" in text,
            "dashboard did not quit with session-exit guidance",
        )
        start("--debug")
        reopened, panes = dashboard_pane("--debug")
        assert reopened["tab_name"] == "dashboard"
        remaining = {f"terminal_{p['id']}" for p in panes}
        assert dashboard not in remaining, "stale workdash tui pane was not closed on restart"
        tui_panes = [
            f"terminal_{p['id']}"
            for p in panes
            if p.get("title") == "workdash tui" and p.get("tab_name") == "dashboard"
        ]
        assert tui_panes == [f"terminal_{reopened['id']}"]
        return f"terminal_{reopened['id']}", shell, tui_panes

    def reopen_dashboard_alone_in_tab(panes):
        dashboard, shell = panes
        # Keep the session alive past the dashboard tab, then leave the stale pane as
        # the tab's only pane: closing it on restart destroys the whole tab.
        action("new-tab", "--name", "work")
        type_in(dashboard, "q")
        wait_for(
            lambda: screen(dashboard),
            lambda text: "Ctrl+Q" in text,
            "dashboard did not quit with session-exit guidance",
        )
        action("close-pane", "-p", shell)
        start("--debug")
        reopened, panes = dashboard_pane("--debug")
        assert reopened["tab_name"] == "dashboard"
        remaining = {f"terminal_{p['id']}" for p in panes}
        assert dashboard not in remaining, "stale workdash tui pane was not closed on restart"
        tui_panes = [
            f"terminal_{p['id']}"
            for p in panes
            if p.get("title") == "workdash tui" and p.get("tab_name") == "dashboard"
        ]
        assert tui_panes == [f"terminal_{reopened['id']}"]
        filter_items(f"terminal_{reopened['id']}")
        return f"terminal_{reopened['id']}", tui_panes

    def verify_reopened_dashboard_and_agent(panes):
        dashboard, shell = panes
        filter_items(dashboard)
        response = wait_for(pane_response, terminal_panes, "could not list terminal panes")
        assert shell in {f"terminal_{p['id']}" for p in terminal_panes(response)}
        wait_for(
            lambda: screen(shell),
            lambda text: "work-in-progress" in text,
            "agent pane lost its draft",
        )

    def verify_reopened_dashboard_and_shell(panes):
        dashboard, shell = panes
        filter_items(dashboard)
        type_in(shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
        wait_for(
            lambda: screen(shell),
            lambda text: "DRAFT:work-in-progress" in text.splitlines(),
            "sibling shell lost its draft",
        )

    def verify_agent_layout(panes):
        dashboard, agent = panes
        response = wait_for(
            pane_response, lambda text: len(terminal_panes(text)) == 2, "panes missing"
        )
        by_id = {f"terminal_{p['id']}": p for p in terminal_panes(response)}
        assert by_id[dashboard]["pane_y"] < by_id[agent]["pane_y"]
        launches = wait_for(
            lambda: (
                (tmp_path / "agent-launches").read_text()
                if (tmp_path / "agent-launches").exists()
                else ""
            ),
            lambda text: len(text.splitlines()) >= 2,
            "agent did not launch",
        )
        assert launches.splitlines()[0] == str(tmp_path)
        assert "manage Workdash projects" in launches
        assert "workdash CLI" in launches and "workdash-control skill" in launches
        assert "Introduce yourself in one or two short lines" in launches
        assert "saying you are available and what you do; stay quiet otherwise" in launches

    def reattach(panes):
        wait_for(
            lambda: screen(panes[0]),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        start()
        wait_for(
            lambda: action("list-clients", check=False),
            lambda text: len(text.splitlines()[1:]) == 2,
            "second client did not attach",
        )
        response = wait_for(pane_response, terminal_panes, "could not list panes")
        assert {f"terminal_{p['id']}" for p in terminal_panes(response)} == set(panes)

    def close_first_terminal(panes):
        wait_for(
            lambda: screen(panes[0]),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        wait_for(
            lambda: action("list-clients", check=False),
            lambda text: bool(text.splitlines()[1:]),
            "first client did not attach",
        )
        pid, _ = clients[0]
        os.kill(pid, signal.SIGHUP)
        wait_for(lambda: os.waitpid(pid, os.WNOHANG)[0], bool, "first client did not exit")

    def verify_dashboard_and_panes_survived(panes):
        from workdash.control.client import WorkdashControlClient

        assert WorkdashControlClient(address).dashboard_session(timeout=2) == name
        assert {f"terminal_{pane['id']}" for pane in terminal_panes(pane_response())} == set(panes)

    try:
        yield {
            "address": address,
            "close_first_terminal": close_first_terminal,
            "verify_dashboard_and_panes_survived": verify_dashboard_and_panes_survived,
            "verify_agent_layout": verify_agent_layout,
            "verify_legacy_layout": verify_legacy_layout,
            "launch_legacy_dashboard": launch_legacy_dashboard,
            "verify_dashboard_and_shell": verify_dashboard_and_shell,
            "verify_reopened_dashboard_and_shell": verify_reopened_dashboard_and_shell,
            "refresh_from_shell": refresh_from_shell,
            "verify_original_dashboard": verify_original_dashboard,
            "reattach": reattach,
            "launch_dashboard": launch_dashboard,
            "verify_dashboard_and_agent": verify_dashboard_and_agent,
            "reopen_dashboard": reopen_dashboard,
            "reopen_dashboard_alone_in_tab": reopen_dashboard_alone_in_tab,
            "verify_reopened_dashboard_and_agent": verify_reopened_dashboard_and_agent,
        }
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd) for pid, fd in clients])


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_selected_address_overrides_zellij_config_environment(tmp_path):
    from workdash.control.client import WorkdashControlClient

    zellij = shutil.which("zellij")
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        address = env.pop("WORKDASH_HOST")
        name = _session_name_for_address(address)
        other_address = f"127.0.0.2:{address.rsplit(':', 1)[1]}"
        Path(env["ZELLIJ_CONFIG_FILE"]).write_text(
            ZELLIJ_TEST_CONFIG
            + f'env {{ WORKDASH_HOST "{other_address}"; WORKDASH_TEST_SENTINEL "from-config"; }}\n'
        )
        pid, fd = _start_dashboard_terminal(script, env, "--host", address)
        try:
            record = Path(env["HOME"]) / ".config/workdash/sessions" / f"{name}.json"
            agent_host = tmp_path / "agent-host"
            deadline = time.monotonic() + 10
            while not (record.exists() and agent_host.exists() and agent_host.read_text()):
                assert time.monotonic() < deadline, "dashboard or agent did not start"
                time.sleep(0.05)
            assert json.loads(record.read_text())["dashboard"]["address"] == address
            assert agent_host.read_text() == address
            assert WorkdashControlClient(address).dashboard_session(timeout=2) == name

            pane_env = tmp_path / "pane-env"
            subprocess.run(
                [
                    zellij,
                    "--session",
                    name,
                    "action",
                    "new-pane",
                    "--",
                    "/bin/sh",
                    "-c",
                    f'printf "%s\\n" "$WORKDASH_HOST" "$WORKDASH_TEST_SENTINEL" > {shlex.quote(str(pane_env))}',
                ],
                env=env,
                capture_output=True,
                check=True,
                timeout=5,
            )
            deadline = time.monotonic() + 5
            while not (pane_env.exists() and pane_env.read_text().endswith("\n")):
                assert time.monotonic() < deadline, "new pane did not report its environment"
                time.sleep(0.05)
            assert pane_env.read_text().splitlines() == [address, "from-config"]
        finally:
            _cleanup_sessions(zellij, env, [(name, pid, fd)])


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_surviving_creator_registers_its_address_after_the_launcher_is_killed(tmp_path):
    zellij = shutil.which("zellij")
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        address = env["WORKDASH_HOST"]
        name = _session_name_for_address(address)
        ready, competing, release, done = (
            shlex.quote(str(tmp_path / marker))
            for marker in ("ready", "competing", "release", "done")
        )
        shim = tmp_path / "zellij"
        shim.write_text(
            "#!/bin/sh\n"
            'if [ "$1" = --layout ] && [ "$3" = attach ] && [ "$4" = -b ]; then\n'
            f'  if [ "$WORKDASH_HOST" = {shlex.quote(address)} ]; then\n'
            "    trap '' HUP\n"
            f'    echo "$$" > {ready}\n'
            f"    while [ ! -e {release} ]; do sleep 0.05; done\n"
            "    trap - HUP\n"
            f'    {shlex.quote(zellij)} "$@"\n'
            "    status=$?\n"
            f"    : > {done}\n"
            '    exit "$status"\n'
            "  fi\n"
            f'  echo "$$" > {competing}\n'
            f"  while [ ! -e {done} ]; do sleep 0.05; done\n"
            "fi\n"
            f'exec {shlex.quote(zellij)} "$@"\n'
        )
        shim.chmod(0o755)
        pid, fd = _start_dashboard_terminal(script, env)
        clients = [(name, pid, fd)]
        previously_owned = {}

        def track_shim(marker, launcher_pid):
            deadline = time.monotonic() + 10
            marker = tmp_path / marker
            while not marker.exists() or not (shim_pid := marker.read_text().strip()):
                assert time.monotonic() < deadline, f"Zellij shim did not write {marker.name}"
                time.sleep(0.05)
            shim_pid = int(shim_pid)
            process = _live_processes()[shim_pid]
            assert process.parent == launcher_pid
            previously_owned[shim_pid, process.started] = name

        try:
            # Both shims must be recorded before their launchers can leave them behind.
            track_shim("ready", pid)
            os.kill(pid, signal.SIGKILL)
            assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == -signal.SIGKILL
            other_address = f"127.0.0.2:{address.rsplit(':', 1)[1]}"
            other_pid, other_fd = _start_dashboard_terminal(
                script, {**env, "WORKDASH_HOST": other_address}
            )
            clients.append((name, other_pid, other_fd))
            track_shim("competing", other_pid)
            (tmp_path / "release").touch()
            _wait_for_initial_pty_output(other_fd, b"Session already exists", timeout=10)
            deadline = time.monotonic() + 10
            while not (exited := os.waitpid(other_pid, os.WNOHANG))[0]:
                assert time.monotonic() < deadline, "competing launcher did not exit"
                time.sleep(0.05)
            assert os.waitstatus_to_exitcode(exited[1]) == 1

            record = Path(env["HOME"]) / ".config/workdash/sessions" / f"{name}.json"
            deadline = time.monotonic() + 10
            while not record.exists():
                assert time.monotonic() < deadline, (
                    "dashboard did not register its inherited address"
                )
                time.sleep(0.05)
            assert json.loads(record.read_text())["dashboard"]["address"] == address
            agent_host = tmp_path / "agent-host"
            while not agent_host.exists() or not (inherited_address := agent_host.read_text()):
                assert time.monotonic() < deadline, "agent did not report its inherited address"
                time.sleep(0.05)
            assert inherited_address == address
            attach_pid, attach_fd = _start_dashboard_terminal(script, env)
            clients.append((name, attach_pid, attach_fd))
            _wait_for_initial_pty_output(attach_fd, b"Workdash is already running", timeout=10)
            deadline = time.monotonic() + 10
            while True:
                attached = subprocess.run(
                    [zellij, "--session", name, "action", "list-clients"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=2,
                    check=True,
                )
                if attached.stdout.splitlines()[1:]:
                    break
                assert time.monotonic() < deadline, "matching launcher did not attach"
                time.sleep(0.05)
        finally:
            deadline = time.monotonic() + 10
            while (tmp_path / "release").exists() and not (tmp_path / "done").exists():
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.05)
            _cleanup_sessions(zellij, env, clients, previously_owned=previously_owned)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("host_flag", [False, True], ids=["environment", "flag"])
def test_reattach_to_new_session_preserves_agent_without_relaunching(tmp_path, host_flag):
    from workdash.control.client import WorkdashControlClient

    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets, host_flag=host_flag):
            panes = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"](panes)
            lifecycle["reattach"](panes)
            address = lifecycle["address"]
            result = WorkdashControlClient(address).request("info")
            assert result["session"] == _session_name_for_address(address)
            assert (tmp_path / "agent-host").read_text() == address
            launches = (tmp_path / "agent-launches").read_text().splitlines()
            assert launches.count(str(tmp_path)) == 1


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_analysis_viewer_renders_and_closes_full_size_floating_pane(tmp_path, monkeypatch):
    from workdash import launcher

    zellij = shutil.which("zellij")
    sockets = _shared_socket_dir()
    monkeypatch.setenv("ZELLIJ_SOCKET_DIR", sockets.name)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    monkeypatch.setenv("ZELLIJ_CONFIG_FILE", str(config))
    name = f"workdash-viewer-{uuid.uuid4().hex[:8]}"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    executable = bin_dir / "workdash"
    executable.write_text(
        f"#!{sys.executable}\nfrom workdash.workdash import main\nraise SystemExit(main())\n"
    )
    executable.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    document = tmp_path / "analysis with spaces.md"
    document.write_text(
        "# Analysis heading\n\n- First item\n- Second item\n\n"
        "| Name | Value |\n| --- | --- |\n| Alpha | Beta |\n\n"
        "```python\nprint('code example')\n```\n\n"
        + "\n\n".join(f"Paragraph {i}" for i in range(40))
        + "\n\n## End of analysis\n"
    )
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    env.update(TERM="xterm-256color", SHELL="/bin/sh", PS1=_SHELL_READY, PATH="/usr/bin:/bin")
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)

    def action(*args):
        return subprocess.run(
            [zellij, "--session", name, "action", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        output = b""
        result = None
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0)[0]:
                try:
                    output += os.read(fd, 65536)
                except OSError:
                    break
            result = action("list-panes", "--json", "--all")
            if result.stdout.strip().startswith("["):
                panes = json.loads(result.stdout)
                if predicate(panes):
                    return panes
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
            time.sleep(0.1)
        status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        pytest.fail(
            f"Zellij pane state not reached (client status: {status}): {result}; PTY: {output!r}"
        )

    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        initial = wait_for(lambda panes: any(not p["is_plugin"] for p in panes))
        initial_ids = {p["id"] for p in initial if not p["is_plugin"]}
        launcher.open_markdown(
            str(document),
            "workdash view",
            format="markdown",
            needs_pane=True,
            zellij_session=name,
            focus=True,
        )
        panes = wait_for(
            lambda panes: any(
                not p["is_plugin"] and p["id"] not in initial_ids and p["is_floating"]
                for p in panes
            )
        )
        viewer = next(p for p in panes if not p["is_plugin"] and p["id"] not in initial_ids)
        original = next(p for p in initial if not p["is_plugin"])
        assert launcher.is_zellij_shell_pane(original)
        for field in ("pane_x", "pane_y", "pane_columns", "pane_rows"):
            assert viewer[field] == original[field], (field, viewer, original)
        pane_id = f"terminal_{viewer['id']}"
        deadline = time.monotonic() + 15
        screen = ""
        while time.monotonic() < deadline:
            screen = action("dump-screen", "--pane-id", pane_id).stdout
            if "code example" in screen:
                break
            time.sleep(0.1)
        for text in (
            "Analysis heading",
            "First item",
            "Second item",
            "Alpha",
            "Beta",
            "code example",
        ):
            assert text in screen
        assert "# Analysis heading" not in screen
        assert "```" not in screen
        running = json.loads(action("list-panes", "--json", "--all").stdout)
        viewer = next(p for p in running if not p["is_plugin"] and p["id"] == viewer["id"])
        assert not launcher.is_zellij_shell_pane(viewer), viewer["pane_command"]
        assert action("send-keys", "End").returncode == 0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            screen = action("dump-screen", "--pane-id", pane_id).stdout
            if "End of analysis" in screen:
                break
            time.sleep(0.1)
        assert "End of analysis" in screen

        assert action("write-chars", "--pane-id", pane_id, "q").returncode == 0
        panes = wait_for(
            lambda panes: all(p["is_plugin"] or p["id"] != viewer["id"] for p in panes)
        )
        assert initial_ids <= {p["id"] for p in panes if not p["is_plugin"]}
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])
        sockets.cleanup()


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_cli_and_api_analysis_preserve_focus_in_real_zellij(tmp_path, monkeypatch):
    import socket
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime
    from unittest.mock import MagicMock

    from workdash.backend import WorkdashBackend
    from workdash.config import AgentConfig, WorkdashConfig
    from workdash.control.client import WorkdashControlClient
    from workdash.control.httpserver.app import WorkdashControlServer
    from workdash.control.session import WorkdashSession
    from workdash.models import WorkItem, WorkItemKind, WorkItemType
    from workdash.workdash import main

    zellij = shutil.which("zellij")
    sockets = _shared_socket_dir()
    monkeypatch.setenv("ZELLIJ_SOCKET_DIR", sockets.name)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    monkeypatch.setenv("ZELLIJ_CONFIG_FILE", str(config))
    name = f"workdash-analysis-focus-{uuid.uuid4().hex[:8]}"
    document = tmp_path / "analysis.md"
    document.write_text("# Analysis")
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    env.update(TERM="xterm-256color", SHELL="/bin/sh", PS1=_SHELL_READY)
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)

    def action(*args):
        return subprocess.run(
            [zellij, "--session", name, "action", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        output = b""
        result = None
        while time.monotonic() < deadline:
            if select.select([fd], [], [], 0)[0]:
                try:
                    output += os.read(fd, 65536)
                except OSError:
                    break
            result = action("list-panes", "--json", "--all")
            if result.stdout.strip().startswith("["):
                panes = json.loads(result.stdout)
                if predicate(panes):
                    return panes
            if os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT):
                break
            time.sleep(0.1)
        status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        pytest.fail(
            f"Zellij pane state not reached (client status: {status}): {result}; PTY: {output!r}"
        )

    def assert_focus_routes_input(pane_id, marker):
        prefix, suffix = marker.rsplit("_", 1)
        sent = action("write-chars", f"printf '{prefix}_%s\\n' {suffix}\n")
        assert sent.returncode == 0, sent
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            screen = action("dump-screen", "--pane-id", pane_id)
            if screen.returncode == 0 and marker in screen.stdout.splitlines():
                return
            time.sleep(0.1)
        pytest.fail(f"{pane_id} did not receive {marker!r}; last screen: {screen!r}")

    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        initial = wait_for(lambda panes: any(not p["is_plugin"] for p in panes))
        original = next(p for p in initial if not p["is_plugin"])
        original_id = f"terminal_{original['id']}"
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        monkeypatch.setenv("WORKDASH_HOST", f"127.0.0.1:{port}")
        item = WorkItem(
            kind=WorkItemKind.TRACKED_ISSUE,
            item_type=WorkItemType.ISSUE,
            repo="owner/repo",
            number=1,
            title="Analysis",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
            url="https://github.com/owner/repo/issues/1",
            analysis="# Analysis",
        )
        backend = MagicMock()
        backend.analyze_item.return_value = str(document)
        session = WorkdashSession(
            config=WorkdashConfig(),
            backend=backend,
            work_items=[item],
            suggestion_markers={},
            zellij_session=name,
            primary_address=("127.0.0.1", port),
        )
        server = WorkdashControlServer(session)
        server.start()
        try:
            client = WorkdashControlClient(f"127.0.0.1:{port}")
            assert action("focus-pane-id", f"terminal_{original['id']}").returncode == 0
            for index, request in enumerate(
                (
                    lambda: client.request("analyze", {"target": "owner/repo#ISSUE-1"})[
                        "cache_used"
                    ],
                    lambda: main(["analyze", "owner/repo#ISSUE-1", "--json"]) == 0,
                )
            ):
                assert request()
                assert_focus_routes_input(original_id, f"CACHED_FOCUS_{index}")
        finally:
            server.stop()

        release = tmp_path / "release-analysis"
        started = tmp_path / "analysis-started"
        agent = tmp_path / "analysis-agent"
        agent.write_text(
            f"#!/bin/sh\nsleep 1\ntouch {shlex.quote(str(started))}\n"
            f"while [ ! -e {shlex.quote(str(release))} ]; do sleep 0.05; done\n"
            "echo 'Fresh analysis result'\n"
        )
        agent.chmod(0o755)
        config = WorkdashConfig(agents={"test": AgentConfig(analyze=str(agent))})
        github = MagicMock()
        github.fetch_analysis_context.return_value = {"body": "Issue context"}
        backend = WorkdashBackend(
            cache_root=tmp_path / "cache", github_client=github, config=config
        )
        monkeypatch.setattr(
            "workdash.control.session.analysis_worktree",
            lambda *a, **kw: nullcontext(str(tmp_path)),
        )
        item.analysis = None
        session = WorkdashSession(
            config=config,
            backend=backend,
            work_items=[item],
            suggestion_markers={},
            zellij_session=name,
            primary_address=("127.0.0.1", port),
        )
        server = WorkdashControlServer(session)
        server.start()
        try:
            client = WorkdashControlClient(f"127.0.0.1:{port}")
            for index, request in enumerate(
                (
                    lambda: (
                        client.request("analyze", {"target": "owner/repo#ISSUE-1"})["status"]
                        == "generated"
                    ),
                    lambda: main(["analyze", "owner/repo#ISSUE-1", "--json"]) == 0,
                )
            ):
                release.unlink(missing_ok=True)
                started.unlink(missing_ok=True)
                backend.analysis_cache.build_cache_path(item).unlink(missing_ok=True)
                item.analysis = None
                with ThreadPoolExecutor(max_workers=1) as executor:
                    future = executor.submit(request)
                    try:
                        pane_title = f"analyse_{tmp_path.name}"
                        panes = wait_for(
                            lambda panes: any(p.get("title") == pane_title for p in panes)
                        )
                        pane = next(p for p in panes if p.get("title") == pane_title)
                        assert pane["tab_name"] == "repo"
                        deadline = time.monotonic() + 15
                        while (
                            not started.exists()
                            and not future.done()
                            and time.monotonic() < deadline
                        ):
                            time.sleep(0.05)
                        if not started.exists():
                            panes = action("list-panes", "--json", "--all")
                            screen = action("dump-screen")
                            outcome = repr(future.exception()) if future.done() else "still running"
                            pytest.fail(
                                f"analysis agent {index} did not start; request: {outcome}; "
                                f"panes: {panes.stdout!r} {panes.stderr!r}; "
                                f"screen: {screen.stdout!r} {screen.stderr!r}"
                            )
                        assert_focus_routes_input(original_id, f"RUNNING_FOCUS_{index}")
                    finally:
                        release.touch()
                    assert future.result(timeout=15)
                    assert (
                        backend.analysis_cache.build_analysis_path(item).read_text().strip()
                        == "Fresh analysis result"
                    )
                    assert_focus_routes_input(original_id, f"FINISHED_FOCUS_{index}")
        finally:
            server.stop()

    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])
        sockets.cleanup()


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("selected", ["custom", "unset"])
@pytest.mark.parametrize("repeat", range(2))
def test_restart_uses_current_host_in_existing_zellij_session(
    tmp_path, monkeypatch, selected, repeat
):
    import socket

    from workdash import dashboard_record
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError
    from workdash.dashboard_record import DashboardRecord, DashboardRecords

    zellij = shutil.which("zellij")
    sockets = _shared_socket_dir()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    # Patch the launcher's default to avoid the real server on port 8765.
    address = f"127.0.0.1:{port}"
    name = _session_name_for_address(address)
    received = tmp_path / "received"
    dashboard = tmp_path / "dashboard.py"
    dashboard.write_text(
        "import os\n"
        "from pathlib import Path\n"
        "import workdash.workdash as cli\n"
        "import workdash.control.httpserver.app as app\n"
        "from workdash.config import WorkdashConfig, AgentConfig\n"
        f"Path({str(received)!r}).write_text(os.environ.get('WORKDASH_HOST', '<unset>'))\n"
        f"app.SERVER_LOG_PATH = Path({str(tmp_path / 'workdash.log')!r})\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.load_config = lambda: WorkdashConfig(github_username='test', open_command='xdg-open', "
        "analysis_viewer={'command': 'workdash view', 'format': 'markdown', 'needs_pane': True}, "
        "agents={'agent': AgentConfig(launch='sh')}, conversational_agent='agent', repositories=('owner/repo',), "
        f"workdir={str(tmp_path)!r}, todo_repository='test/todos')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main(['--persistent-pane']))\n"
    )
    wrapper = tmp_path / "wrapper.py"
    wrapper.write_text(
        "import sys\n"
        "import workdash.control.session as control\n"
        "from workdash import launcher\n"
        "import workdash.workdash as cli\n"
        "from workdash.config import WorkdashConfig\n"
        f"launcher._build_direct_workdash_command = lambda args: [{sys.executable!r}, {str(dashboard)!r}]\n"
        "launcher.os.execvp = lambda *args: sys.exit(0)\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.WorkdashCommands.preload_config = lambda self: WorkdashConfig()\n"
        + (f"control.SERVER_PORT = {port}\n" if selected == "unset" else "")
        + "raise SystemExit(cli.main(['--debug']))\n"
    )
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "WORKDASH_HOST"):
        env.pop(key, None)
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    env.update(
        TERM="xterm-256color",
        HOME=_temporary_home(tmp_path),
        SHELL="/bin/sh",
        ZELLIJ_CONFIG_FILE=str(config),
        ZELLIJ_SOCKET_DIR=sockets.name,
        PS1=_SHELL_READY,
    )
    monkeypatch.setattr(
        dashboard_record, "SESSIONS_DIR", Path(env["HOME"]) / ".config/workdash/sessions"
    )
    DashboardRecords().register_dashboard(DashboardRecord(name, None, address))
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)
    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        current = {**env, "WORKDASH_HOST": address} if selected == "custom" else env
        subprocess.run([sys.executable, str(wrapper)], env=current, check=True, timeout=15)
        deadline = time.monotonic() + 15
        client = WorkdashControlClient(address)
        while time.monotonic() < deadline:
            try:
                result = client.request("info")
                break
            except WorkdashControlError:
                time.sleep(0.1)
        else:
            pytest.fail(
                f"dashboard did not listen on {address}; received {received.read_text() if received.exists() else 'nothing'}"
            )
        assert received.read_text() == address
        assert result["session"] == name
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])
        sockets.cleanup()


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    ("keys", "prefer_cache"), [(["v"], True), (["a", "1"], False)], ids=["view", "perform"]
)
@pytest.mark.parametrize("repeat", range(2))
def test_dashboard_analysis_focuses_viewer_in_real_zellij(tmp_path, keys, prefer_cache, repeat):
    import socket

    sockets = _shared_socket_dir()
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    zellij = shutil.which("zellij")
    name = f"dashboard-focus-{uuid.uuid4().hex[:8]}"
    document = tmp_path / "analysis.md"
    document.write_text("# Dashboard analysis\n\nViewer has focus.\n")
    harness = tmp_path / "dashboard.py"
    harness.write_text(
        "from datetime import UTC, datetime\n"
        "from pathlib import Path\n"
        "import os\n"
        f"Path({str(tmp_path / 'host')!r}).write_text(os.environ['WORKDASH_HOST'])\n"
        "import workdash.workdash as cli\n"
        "import workdash.control.httpserver.app as app\n"
        "import workdash.control.session as control\n"
        "from workdash.config import WorkdashConfig, AgentConfig\n"
        "from workdash.models import WorkItem, WorkItemKind, WorkItemType\n"
        "now = datetime.now(UTC)\n"
        "item = WorkItem(kind=WorkItemKind.ASSIGNED_ISSUE, item_type=WorkItemType.ISSUE, "
        "repo='owner/repo', number=1, title='Test issue', created_at=now, updated_at=now, "
        "url='https://example.com/1', analyzed_at=now)\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.load_config = lambda: WorkdashConfig(github_username='test', open_command='xdg-open', "
        f"analysis_viewer={{'command': '{sys.executable} -m workdash view', "
        "'format': 'markdown', 'needs_pane': True}, "
        "agents={'agent': AgentConfig(analyze='unused', launch='sh')}, conversational_agent='agent', repositories=('owner/repo',), "
        f"workdir={str(tmp_path)!r}, todo_repository='test/todos')\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([item], {})\n"
        "def analyze(self, **kwargs):\n"
        f"    Path({str(tmp_path / 'choice')!r}).write_text(str(kwargs['prefer_cache']))\n"
        f"    return {{'path': {str(document)!r}}}\n"
        "control.WorkdashSession.analyze = analyze\n"
        f"app.SERVER_LOG_PATH = Path({str(tmp_path / 'workdash.log')!r})\n"
        "raise SystemExit(cli.main([]))\n"
    )
    shell = tmp_path / "shell"
    shell.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(harness))}\n")
    shell.chmod(0o755)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        env.pop(key, None)
    env.update(
        TERM="xterm-256color",
        SHELL=str(shell),
        WORKDASH_HOST=f"127.0.0.1:{port}",
        ZELLIJ_SOCKET_DIR=sockets.name,
        HOME=_temporary_home(tmp_path),
        ZELLIJ_CONFIG_FILE=str(config),
        XDG_CACHE_HOME=str(tmp_path / "cache"),
    )
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        os.execve(zellij, [zellij, "--session", name], env)

    def action(*args):
        return subprocess.run(
            [zellij, "--session", name, "action", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
        )

    try:
        deadline = time.monotonic() + 20
        output = b""
        while time.monotonic() < deadline and b"Test issue" not in output:
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    output += os.read(fd, 65536)
                except OSError:
                    break
        if b"Test issue" not in output:
            result = action("dump-screen")
            pytest.fail(f"dashboard did not start: stderr={result.stderr!r}, PTY={output!r}")
        assert action("write-chars", "a").returncode == 0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            screen = action("dump-screen").stdout
            if "View current analysis" in screen:
                break
            time.sleep(0.1)
        assert "View current analysis" in screen
        for key in keys:
            assert action("write-chars", key).returncode == 0
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            screen = action("dump-screen").stdout
            if "Dashboard analysis" in screen:
                break
            time.sleep(0.1)
        assert "Dashboard analysis" in screen
        assert (tmp_path / "choice").read_text() == str(prefer_cache)
        assert (tmp_path / "host").read_text() == env["WORKDASH_HOST"]
        assert action("write-chars", "q").returncode == 0
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            screen = action("dump-screen").stdout
            if "Test issue" in screen:
                break
            time.sleep(0.1)
        assert "Test issue" in screen
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])
        sockets.cleanup()


@contextmanager
def running_dashboard_return(
    tmp_path, *, has_pane=True, duplicate_tab=False, new_last_input=False, last_detach=False
):
    zellij = shutil.which("zellij")
    address = _free_dashboard_address()
    name = _session_name_for_address(address)
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "XDG_CONFIG_HOME"):
        env.pop(key, None)
    shell = tmp_path / "shell"
    dashboard = tmp_path / "dashboard.py"
    dashboard.write_text(
        "import workdash.workdash as cli\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main())\n"
    )
    shell.write_text(
        f'#!/bin/sh\necho FIRST_PANE_STARTED\nif [ "$ZELLIJ_PANE_ID" = {1 if duplicate_tab else 0} ]; then exec {shlex.quote(sys.executable)} '
        f"{shlex.quote(str(dashboard))}; fi\necho DASHBOARD_PANE_$ZELLIJ_PANE_ID\nexec /bin/sh\n"
    )
    shell.chmod(0o755)
    sockets = _shared_socket_dir()
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    home = _temporary_home(tmp_path)
    (tmp_path / "home" / ".config" / "workdash" / "config.json").write_text(
        json.dumps(
            {
                "github_username": "test",
                "open": "xdg-open",
                "analysis_viewer": {
                    "command": "workdash view",
                    "format": "markdown",
                    "needs_pane": True,
                },
                "agents": {"agent": {"analyze": "", "launch": "sh"}},
                "conversational_agent": "agent",
                "repositories": ["owner/repo"],
                "workdir": "/tmp",
                "todo_repository": "test/todos",
            }
        ),
        encoding="utf-8",
    )
    env.update(
        TERM="xterm-256color",
        HOME=home,
        SHELL=str(shell),
        WORKDASH_HOST=address,
        ZELLIJ_SOCKET_DIR=sockets.name,
        ZELLIJ_CONFIG_FILE=str(config),
        XDG_CACHE_HOME=str(tmp_path / "cache"),
    )
    if new_last_input:
        wrapper_dir = tmp_path / "bin"
        wrapper_dir.mkdir()
        wrapper = wrapper_dir / "zellij"
        wrapper.write_text(
            "#!/bin/sh\n"
            'if [ "$3" = action ] && [ "$4" = go-to-tab-by-id ]; then\n'
            f"  touch {shlex.quote(str(tmp_path / 'focus-pending'))}\n"
            f"  while [ ! -e {shlex.quote(str(tmp_path / 'focus-release'))} ]; do sleep 0.01; done\n"
            "fi\n"
            f'exec {shlex.quote(zellij)} "$@"\n'
        )
        wrapper.chmod(0o755)
        env["PATH"] = f"{wrapper_dir}:{env['PATH']}"
    sessions = []
    output = bytearray()
    returning_output = bytearray()
    stop_draining = threading.Event()
    drain_threads = []

    def drain(fd, capture):
        while not stop_draining.is_set():
            try:
                if select.select([fd], [], [], 0.1)[0]:
                    capture.extend(os.read(fd, 65536))
            except OSError:
                return

    def start_terminal(capture, executable, *args):
        pid, fd = _start_dashboard_terminal(executable, env, *args)
        thread = threading.Thread(target=drain, args=(fd, capture), daemon=True)
        thread.start()
        drain_threads.append(thread)
        return pid, fd

    def action(*args, check=True):
        return subprocess.run(
            [zellij, "--session", name, "action", *args],
            env=env,
            capture_output=True,
            text=True,
            timeout=5,
            check=check,
        )

    def wait_for(predicate):
        deadline = time.monotonic() + 15
        result = None
        while time.monotonic() < deadline:
            try:
                result = action("list-panes", "--json", "--all", "--tab", check=False)
                if result.returncode == 0:
                    panes = json.loads(result.stdout)
                    if isinstance(panes, list) and predicate(panes):
                        return panes
            except subprocess.TimeoutExpired as error:
                result = error
            except json.JSONDecodeError:
                pass
            time.sleep(0.1)
        process = subprocess.run(
            ["ps", "-o", "pid,ppid,state,wchan,args", "-p", str(sessions[0][1])],
            capture_output=True,
            text=True,
        ).stdout
        pytest.fail(
            f"Zellij state not reached; last pane response: {result!r}; PTY: {output[-3000:]!r}; {process}"
        )

    def wait_for_screen(pane_id, text, *, seconds=10, interval=0.1, whole_line=False):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            screen = action("dump-screen", "--pane-id", pane_id).stdout
            if text in (screen.splitlines() if whole_line else screen):
                return
            time.sleep(interval)
        pytest.fail(f"{pane_id} did not show {text!r}:\n{screen}")

    def shell_command(command):
        action("write-chars", "--pane-id", work_pane, command)
        action("send-keys", "--pane-id", work_pane, "Enter")

    def leave_draft():
        shell_command("draft=work-in-progress; echo ready")
        wait_for_screen(work_pane, "ready", seconds=5, whole_line=True)

    def detach():
        action("detach")
        deadline = time.monotonic() + 5
        while action("list-clients").stdout.splitlines()[1:]:
            assert time.monotonic() < deadline, "last client did not detach"
            time.sleep(0.01)

    def attach():
        nonlocal returning_fd, returning_client
        args = ["-m", "workdash"]
        if new_last_input:
            args.append("--refresh")
        child, returning_fd = start_terminal(returning_output, sys.executable, *args)
        sessions.append((name, child, returning_fd))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = action("list-clients", check=False)
            if result.returncode == 0:
                rows = result.stdout.splitlines()[1:]
                new_clients = [
                    row.split() for row in rows if last_detach or row.split()[0] != client_id
                ]
                if len(new_clients) == 1 and (last_detach or new_clients[0][1] == work_pane):
                    returning_client = new_clients[0][0]
                    return returning_output
            time.sleep(0.01)
        pytest.fail(f"new client did not attach: {result!r}; CLI PTY: {returning_output[-3000:]!r}")

    def send_input_before_focus():
        deadline = time.monotonic() + 5
        while not (tmp_path / "focus-pending").exists():
            assert time.monotonic() < deadline, "focus action was not issued"
            time.sleep(0.01)
        clients = action("list-clients").stdout.splitlines()[1:]
        assert any(line.split()[:2] == [client_id, work_pane] for line in clients)
        os.write(returning_fd, b"printf 'NEW_CLIENT_%s\\n' INPUT_PROOF\n")
        wait_for_screen(work_pane, "NEW_CLIENT_INPUT_PROOF", seconds=5, interval=0.01)
        (tmp_path / "focus-release").touch()

    def wait_for_client_on_pane(pane_id, *, client=None):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            result = action("list-clients", check=False)
            if result.returncode == 0:
                for row in result.stdout.splitlines()[1:]:
                    fields = row.split()
                    if fields[1:2] == [pane_id] and (client is None or fields[0] == client):
                        return fields[0]
            time.sleep(0.1)
        pytest.fail(
            f"client {client or '(original)'} did not focus {pane_id}; last response: {result!r}"
        )

    def press_filter():
        wait_for_client_on_pane(dashboard_pane, client=returning_client)
        os.write(returning_fd, b"/")

    def verify_original_dashboard():
        wait_for_screen(dashboard_pane, "Filter items by type")
        live_panes = wait_for(bool)
        assert [p["id"] for p in live_panes if p["title"] == "workdash tui"] == [pane["id"]]

    def verify_shell_draft():
        shell_command('printf "DRAFT:%s\\n" "$draft"')
        wait_for_screen(work_pane, "DRAFT:work-in-progress", seconds=5, whole_line=True)

    def verify_focus_and_input():
        focused_pane = dashboard_pane if has_pane else work_pane
        wait_for_client_on_pane(focused_pane, client=client_id)
        if has_pane:
            os.write(fd, b"/")
            wait_for_screen(focused_pane, "Filter items by type")
            os.write(fd, b"FOCUSED_INPUT_PROOF")
        else:
            os.write(returning_fd, b"printf 'FOCUSED_%s\\n' INPUT_PROOF\n")
        wait_for_screen(focused_pane, "FOCUSED_INPUT_PROOF")
        if has_pane:
            clients = action("list-clients").stdout.splitlines()[1:]
            assert any(line.split()[:2] == [returning_client, work_pane] for line in clients)
            os.write(returning_fd, b"printf 'NEW_CLIENT_%s\\n' INPUT_PROOF\n")
            wait_for_screen(work_pane, "NEW_CLIENT_INPUT_PROOF")

    returning_fd = returning_client = None
    try:
        pid, fd = start_terminal(output, zellij, "--session", name)
        sessions.append((name, pid, fd))
        deadline = time.monotonic() + 15
        while b"FIRST_PANE_STARTED" not in output:
            assert time.monotonic() < deadline, f"initial pane did not start: {output[-4000:]!r}"
            time.sleep(0.1)
        panes = wait_for(lambda ps: any(not p["is_plugin"] for p in ps))
        if duplicate_tab:
            action("rename-tab", "renamed")
            action("new-tab", "--name", "dashboard")
            panes = wait_for(lambda ps: any(not p["is_plugin"] and p["id"] == 1 for p in ps))
        record = tmp_path / "home" / ".config" / "workdash" / "sessions" / f"{name}.json"
        deadline = time.monotonic() + 20
        while not record.exists():
            assert time.monotonic() < deadline, f"dashboard did not start: {output[-4000:]!r}"
            time.sleep(0.1)
        panes = wait_for(lambda ps: any(p["title"] == "workdash tui" for p in ps))
        pane = next(p for p in panes if not p["is_plugin"] and p["title"] == "workdash tui")
        action("rename-tab", "renamed")
        action("new-pane")
        wait_for(lambda ps: sum(not p["is_plugin"] for p in ps) == (3 if duplicate_tab else 2))
        if last_detach:
            action("new-pane")
            wait_for(lambda ps: sum(not p["is_plugin"] for p in ps) == 3)
        if duplicate_tab:
            action("go-to-tab", "1")
            other = next(p for p in panes if not p["is_plugin"] and p["id"] == 0)
        else:
            action("new-tab", "--name", "other")
            panes = wait_for(lambda ps: any(p.get("tab_name") == "other" for p in ps))
            other = next(p for p in panes if p.get("tab_name") == "other" and not p["is_plugin"])
        if not has_pane:
            data = json.loads(record.read_text())
            data["dashboard"]["pane_id"] = None
            record.write_text(json.dumps(data))
        work_pane = f"terminal_{other['id']}"
        dashboard_pane = f"terminal_{pane['id']}"
        client_id = wait_for_client_on_pane(work_pane)
        # Let Zellij handle the original client's input before another client attaches.
        os.write(fd, b"printf 'ORIGINAL_CLIENT_%s\\n' READY\n")
        wait_for_screen(work_pane, "ORIGINAL_CLIENT_READY", seconds=5, whole_line=True)
        yield {
            "leave_draft": leave_draft,
            "detach": detach,
            "attach": attach,
            "send_input_before_focus": send_input_before_focus,
            "press_filter": press_filter,
            "verify_original_dashboard": verify_original_dashboard,
            "verify_shell_draft": verify_shell_draft,
            "verify_focus_and_input": verify_focus_and_input,
        }
    finally:
        if new_last_input:
            (tmp_path / "focus-release").touch()
        stop_draining.set()
        for thread in drain_threads:
            thread.join()
        _cleanup_sessions(zellij, env, sessions)
        sockets.cleanup()


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize(
    "has_pane,duplicate_tab",
    [(False, False), (True, False), (True, True)],
)
def test_attach_running_dashboard_focuses_its_pane(tmp_path, attempt, has_pane, duplicate_tab):
    with running_dashboard_return(
        tmp_path, has_pane=has_pane, duplicate_tab=duplicate_tab
    ) as dashboard:
        dashboard["attach"]()
        dashboard["verify_focus_and_input"]()


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("attempt", range(2))
def test_attach_after_last_client_detaches_from_other_tab(tmp_path, attempt):
    with running_dashboard_return(tmp_path, last_detach=True) as dashboard:
        dashboard["leave_draft"]()
        dashboard["detach"]()
        dashboard["attach"]()
        dashboard["press_filter"]()
        dashboard["verify_original_dashboard"]()
        dashboard["verify_shell_draft"]()


@pytest.mark.private_zellij_server
def test_move_live_plugin_pane_preserves_identity(monkeypatch):
    from workdash.launcher import zellij as zellij_client

    with private_live_zellij_session(monkeypatch) as name:
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args, check=True):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=check,
                timeout=15,
            )

        action("new-pane", "--plugin", "zellij:compact-bar", "--name", "move-target")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            panes = zellij_client.load_zellij_panes(name)
            targets = [p for p in panes if p.get("is_plugin") and p.get("title") == "move-target"]
            if targets:
                break
            time.sleep(0.1)
        assert len(targets) == 1
        pane_id = f"plugin_{targets[0]['id']}"
        outcome = {}

        def move():
            try:
                outcome["result"] = zellij_client.move_live_panes_to_group_tab(
                    name, [pane_id], "project", context="test"
                )
            except Exception as error:  # noqa: BLE001
                outcome["error"] = error

        thread = threading.Thread(target=move)
        thread.start()
        _wait_for_plugin_permission_prompt(action)
        action("write-chars", "y")
        thread.join(timeout=20)
        assert not thread.is_alive()
        assert "error" not in outcome
        assert outcome["result"]["pane_ids"] == [pane_id]
        panes = zellij_client.load_zellij_panes(name)
        target = next(p for p in panes if p.get("is_plugin") and p.get("id") == targets[0]["id"])
        assert target["title"] == "move-target"
        assert target["tab_name"] == "project"
        _assert_move_plugin_cleanup(zellij_client, name)
