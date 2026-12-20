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
                        zellij, env, by_name, pane_groups=pane_groups, deadline=discovery_deadline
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
            owned.update(_session_processes(zellij, env, by_name, pane_groups=pane_groups))
            for name in by_name:
                with suppress(subprocess.TimeoutExpired):
                    subprocess.run(
                        [zellij, "delete-session", "--force", name],
                        env=env,
                        capture_output=True,
                        timeout=1,
                        start_new_session=True,
                    )
            owned.update(_session_processes(zellij, env, by_name))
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


def _session_processes(zellij, env, sessions, *, pane_groups=None, deadline=None):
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
        "raise SystemExit(cli.main(['--persistent-pane']))\n"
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
        yield name, fd
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])


@contextmanager
def live_zellij_session(monkeypatch, *, config=None, with_pty=False):
    """A uniquely-named session on the shared per-session Zellij server."""
    with _shared_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config) as (name, fd):
            yield (name, fd) if with_pty else name


@contextmanager
def private_live_zellij_session(monkeypatch, *, config=None, width=120):
    """A uniquely-named session on a private per-test Zellij server."""
    with _private_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config, width=width) as (name, _):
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
        return subprocess.run(
            [script, "--host", _free_dashboard_address()],
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
        )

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
        yield (
            original_address,
            conflict_with_host_flag,
            start_second_on_free_address,
            verify_both_dashboards,
        )
    finally:
        _cleanup_sessions(shutil.which("zellij"), env, sessions)


def _dashboard_startup_environment(tmp_path, sockets):
    from workdash.config import AgentConfig, WorkdashConfig, save_config

    agent = tmp_path / "agent"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"with open({str(tmp_path / 'agent-launches')!r}, 'a') as f:\n"
        "    f.write(os.getcwd() + '\u005cn' + sys.argv[1] + '\u005cn'\n"
        "            + os.environ['ZELLIJ_PANE_ID'] + ':' + os.environ['WORKDASH_HOST'] + '\u005cn')\n"
        f"with open({str(tmp_path / 'assistant-pids')!r}, 'a') as f:\n"
        "    print(os.getpid(), file=f)\n"
        f"print({_SHELL_READY!r}, flush=True)\n"
        "for line in sys.stdin:\n"
        "    print('Received: ' + line.strip(), flush=True)\n"
    )
    agent.chmod(0o755)
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        "import workdash.workdash as cli\n"
        "if '--persistent-pane' in sys.argv:\n"
        f"    with open({str(tmp_path / 'dashboard-pids')!r}, 'a') as f:\n"
        "        print(os.getpid(), file=f)\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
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
    home = _temporary_home(tmp_path)
    save_config(
        WorkdashConfig(
            github_username="test",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={
                "first": AgentConfig(launch="wrong-agent"),
                "second": AgentConfig(launch=str(agent)),
            },
            conversational_agent="second",
            repositories=("owner/repo",),
            workdir=str(tmp_path),
            todo_repository="test/todos",
        ),
        Path(home) / ".config/workdash/config.json",
    )
    env.update(
        TERM="xterm-256color",
        HOME=home,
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


def _start_dashboard_terminal(script, env, *args, rows=40, columns=120):
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))
        os.execve(str(script), [str(script), *args], env)
    os.set_blocking(fd, False)
    return pid, fd


def is_vertical_tiled_split(top, bottom):
    return (
        top["tab_id"] == bottom["tab_id"]
        and all(
            not any(
                p[flag]
                for flag in (
                    "is_plugin",
                    "exited",
                    "is_held",
                    "is_floating",
                    "is_fullscreen",
                    "is_suppressed",
                )
            )
            for p in (top, bottom)
        )
        and top["pane_x"] == bottom["pane_x"]
        and top["pane_columns"] == bottom["pane_columns"]
        and top["pane_y"] + top["pane_rows"] <= bottom["pane_y"]
    )


@contextmanager
def dashboard_restart(tmp_path, sockets, *, rows=40, columns=120):
    zellij = shutil.which("zellij")
    script, env = _dashboard_startup_environment(tmp_path, sockets)
    name = _session_name_for_address(env["WORKDASH_HOST"])
    clients = []
    client_output = {}

    def start(*args, executable=script, address=None):
        terminal_env = env if address is None else {**env, "WORKDASH_HOST": address}
        pid, fd = _start_dashboard_terminal(
            executable, terminal_env, *args, rows=rows, columns=columns
        )
        clients.append((pid, fd))
        return fd

    def action(*args, check=True):
        result = subprocess.run(
            [zellij, "--session", name, "action", *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
        )
        if check and result.returncode:
            pytest.fail(f"Zellij action {args} failed: {result.stderr} {result.stdout}")
        return result.stdout

    def panes():
        try:
            response = json.loads(action("list-panes", "--json", "--all", check=False))
        except json.JSONDecodeError:
            return {}
        return {f"terminal_{p['id']}": p for p in response if not p["is_plugin"]}

    def wait_for(read, matches, description):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                result = read()
            except subprocess.TimeoutExpired as error:
                result = error
                ready = False
            else:
                ready = matches(result)
            for _, fd in clients:
                if select.select([fd], [], [], 0)[0]:
                    try:
                        client_output.setdefault(fd, bytearray()).extend(os.read(fd, 65536))
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
            if ready:
                return result
            time.sleep(0.1)
        pytest.fail(
            f"{name}: {description}; last result: {result!r}; "
            f"client output: {[(fd, bytes(output[-2000:])) for fd, output in client_output.items()]!r}"
        )

    def screen(pane):
        return action("dump-screen", "--pane-id", pane, check=False)

    def wait_for_screen(pane, text, *, whole_line=False):
        return wait_for(
            lambda: screen(pane),
            lambda output: text in (output.splitlines() if whole_line else output),
            f"{pane} did not show {text!r}",
        )

    def approve_move(fd):
        wait_for(
            lambda: client_output.get(fd, b""),
            lambda output: b"asks permission to:" in output,
            "permission prompt did not reach the returning terminal",
        )
        os.write(fd, b"y")

    def type_in(pane, text, *, enter=False):
        action("write-chars", "--pane-id", pane, text)
        if enter:
            action("send-keys", "--pane-id", pane, "Enter")

    def dashboard_pane(option):
        current = wait_for(
            panes,
            lambda current: any(option in str(p.get("pane_command")) for p in current.values()),
            f"dashboard with {option} did not start",
        )
        return next(
            pane_id for pane_id, p in current.items() if option in str(p.get("pane_command"))
        )

    def filter_open(text):
        # Under load the dialog can paint only its border; the dashboard screen itself
        # has no box-drawing characters, so the border means the dialog is open.
        return "Filter items by type" in text or "parser" in text or "└──" in text

    def filter_items(pane):
        wait_for(
            lambda: screen(pane), lambda text: "Loaded 0 item(s)." in text, "dashboard not ready"
        )
        # Interact only with a focused pane, like an attached client would.
        action("focus-pane-id", pane, check=False)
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

    def launch_dashboard(side_by_side=False, relocated=None, *, in_existing_session=False):
        if in_existing_session:
            starter = tmp_path / "foreign-session"
            starter.write_text(f'#!/bin/sh\nexec "{zellij}" --session "{name}"\n')
            starter.chmod(0o755)
            fd = start(executable=starter)
            (shell,) = wait_for(panes, bool, "foreign session did not start")
            wait_for_screen(shell, _SHELL_READY.rstrip())
            assert panes()[shell]["tab_name"] != "dashboard"
            type_in(shell, shlex.quote(str(script)), enter=True)
            dashboard, agent = dashboard_split()
            wait_for_screen(agent, _SHELL_READY.rstrip())
            return fd, dashboard, agent
        if side_by_side or relocated:
            layout = tmp_path / "side-by-side.kdl"
            layout.write_text(
                f'session_name "{name}"\nlayout {{\n tab name="{"project" if relocated == "tui" else "dashboard"}" split_direction="vertical" {{\n'
                f'  pane name="workdash tui" command="{script}" {{ args "--persistent-pane"; }}\n'
                + (
                    f' }}\n tab name="{"dashboard" if relocated == "tui" else "project"}" {{\n'
                    if relocated
                    else ""
                )
                + f'  pane name="workdash assistant" command="{tmp_path / "agent"}" {{ args "prompt"; }}\n'
                + " }\n}\n"
            )
            starter = tmp_path / "side-by-side"
            starter.write_text(f'#!/bin/sh\nexec "{zellij}" --layout "{layout}"\n')
            starter.chmod(0o755)
            fd = start(executable=starter)
        else:
            fd = start()
        dashboard = dashboard_pane("--persistent-pane")
        current = wait_for(
            panes, lambda current: len(current) == 2, "dashboard panes did not start"
        )
        agent = next(
            p for p in current if p != dashboard and current[p]["title"] == "workdash assistant"
        )
        if side_by_side:
            assert current[dashboard]["pane_x"] != current[agent]["pane_x"]
        if relocated:
            assert current[dashboard]["tab_name"] != current[agent]["tab_name"]
        wait_for_screen(agent, _SHELL_READY.rstrip())
        return fd, dashboard, agent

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
        fd = start(executable=legacy)
        dashboard = dashboard_pane("--persistent-pane")
        current = wait_for(
            panes, lambda current: len(current) == 2, "legacy dashboard panes did not start"
        )
        shell = next(p for p in current if p != dashboard)
        wait_for_screen(shell, _SHELL_READY.rstrip())
        wait_for_screen(dashboard, "Loaded 0 item(s).")
        return fd, dashboard, shell

    def dashboard_split():
        def layout():
            return sorted(
                ((pane_id, p) for pane_id, p in panes().items() if p["tab_name"] == "dashboard"),
                key=lambda entry: entry[1]["pane_y"],
            )

        (dashboard, _), (agent, agent_pane) = wait_for(
            layout,
            lambda entries: (
                [p["title"] for _, p in entries] == ["workdash tui", "workdash assistant"]
                and is_vertical_tiled_split(entries[0][1], entries[1][1])
            ),
            "dashboard layout was not restored",
        )
        launches = tmp_path / "agent-launches"
        wait_for(
            lambda: launches.read_text() if launches.exists() else "",
            lambda text: f"{agent_pane['id']}:{env['WORKDASH_HOST']}" in text.splitlines(),
            "configured agent did not launch in the assistant pane with the dashboard address",
        )
        return dashboard, agent

    def focused_clients():
        return dict(row.split()[:2] for row in action("list-clients").splitlines()[1:])

    def attach(*, address=None):
        before = focused_clients()
        fd = start(address=address)
        (client,) = wait_for(
            lambda: focused_clients().keys() - before.keys(), bool, "new client did not attach"
        )
        return fd, client

    def switch_to_other_tab():
        action("new-tab", "--name", "other")
        other = next(pane_id for pane_id, pane in panes().items() if pane["tab_name"] == "other")
        wait_for(
            focused_clients,
            lambda clients: other in clients.values(),
            "original client did not focus the other tab",
        )
        return other

    try:
        yield {
            "start": start,
            "address": env["WORKDASH_HOST"],
            "action": action,
            "panes": panes,
            "wait_for": wait_for,
            "wait_for_screen": wait_for_screen,
            "approve_move": approve_move,
            "type_in": type_in,
            "dashboard_pane": dashboard_pane,
            "filter_items": filter_items,
            "launch_dashboard": launch_dashboard,
            "launch_legacy_dashboard": launch_legacy_dashboard,
            "dashboard_split": dashboard_split,
            "focused_clients": focused_clients,
            "client_output": client_output,
            "attach": attach,
            "switch_to_other_tab": switch_to_other_tab,
        }
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd) for pid, fd in clients])


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("repeat", range(2))
def test_attaching_at_a_same_port_alias_reuses_the_running_dashboard(tmp_path, repeat):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with _shared_socket_dir() as sockets, dashboard_restart(tmp_path, sockets) as lifecycle:
        _, dashboard, assistant = lifecycle["launch_dashboard"]()
        lifecycle["wait_for_screen"](dashboard, "Loaded 0 item(s).")
        address = lifecycle["address"]
        alias = f"127.0.0.2:{address.split(':')[1]}"
        original = _session_name_for_address(address)
        assert WorkdashControlClient(address).dashboard_session() == original
        fd, _ = lifecycle["attach"](address=alias)
        lifecycle["wait_for"](
            lambda: lifecycle["client_output"].get(fd, b""),
            lambda output: b"Workdash is already running" in output,
            "same-port alias did not reuse the original dashboard",
        )
        assert lifecycle["dashboard_split"]() == (dashboard, assistant)
        assert WorkdashControlClient(address).dashboard_session() == original
        with pytest.raises(WorkdashControlError) as absent:
            WorkdashControlClient(alias).dashboard_session(timeout=1)
        assert absent.value.code == "server_unreachable"


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_to_new_session_preserves_agent_without_relaunching(tmp_path):
    with _shared_socket_dir() as sockets, dashboard_restart(tmp_path, sockets) as lifecycle:
        fd, dashboard, agent = lifecycle["launch_dashboard"]()
        assert lifecycle["dashboard_split"]() == (dashboard, agent)
        lifecycle["filter_items"](dashboard)
        lifecycle["type_in"](agent, "work-in-progress")
        lifecycle["wait_for_screen"](agent, "work-in-progress")
        lifecycle["switch_to_other_tab"]()
        os.write(fd, b"\x0fd")  # Ctrl+O, then d
        lifecycle["wait_for"](
            lifecycle["focused_clients"], lambda clients: not clients, "last client did not detach"
        )
        _, client = lifecycle["attach"]()
        lifecycle["wait_for"](
            lifecycle["focused_clients"],
            lambda clients: clients.get(client) == dashboard,
            "returning client did not focus the dashboard",
        )
        assert lifecycle["dashboard_split"]() == (dashboard, agent)
        lifecycle["filter_items"](dashboard)
        lifecycle["wait_for_screen"](agent, "work-in-progress")
        launches = (tmp_path / "agent-launches").read_text().splitlines()
        assert launches.count(str(tmp_path)) == 1


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_restart_creates_missing_dashboard_tab_without_moving_panes(tmp_path):
    with _shared_socket_dir() as sockets, dashboard_restart(tmp_path, sockets) as lifecycle:
        _, dashboard, agent = lifecycle["launch_dashboard"]()
        lifecycle["wait_for_screen"](dashboard, "Loaded 0 item(s).")
        tab_id = lifecycle["panes"]()[dashboard]["tab_id"]
        other = lifecycle["switch_to_other_tab"]()
        lifecycle["type_in"](dashboard, "q")
        lifecycle["wait_for_screen"](dashboard, "Ctrl+Q")
        lifecycle["action"]("close-tab", "--tab-id", str(tab_id))
        lifecycle["wait_for"](
            lifecycle["panes"], lambda panes: panes.keys() == {other}, "dashboard tab did not close"
        )

        lifecycle["start"]("--debug")
        reopened, assistant = lifecycle["dashboard_split"]()
        lifecycle["filter_items"](reopened)
        assert reopened != dashboard and assistant != agent
        assert lifecycle["panes"]().keys() == {other, reopened, assistant}
        assert lifecycle["panes"]()[other]["tab_name"] == "other"


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize(
    "layout",
    [
        "inverted",
        "side-by-side",
        "floating",
        "assistant",
        "tui",
        "floating-tui",
        "wide",
        "wide-foreign",
        "wide-new-tab",
    ],
)
def test_reattach_preserves_rearranged_dashboard(tmp_path, layout):
    rows, columns = (24, 170) if layout.startswith("wide") else (40, 120)
    with (
        _shared_socket_dir() as sockets,
        dashboard_restart(tmp_path, sockets, rows=rows, columns=columns) as lifecycle,
    ):
        original, dashboard, agent = lifecycle["launch_dashboard"](
            side_by_side=layout in ("side-by-side", "wide-foreign"),
            relocated=layout if layout in ("assistant", "tui") else None,
            in_existing_session=layout == "wide-new-tab",
        )
        other_panes = {
            k: p["tab_id"] for k, p in lifecycle["panes"]().items() if k not in (dashboard, agent)
        }
        if layout == "inverted":
            lifecycle["action"]("move-pane", "down", "--pane-id", dashboard)
            lifecycle["wait_for"](
                lifecycle["panes"],
                lambda panes: panes[dashboard]["pane_y"] > panes[agent]["pane_y"],
                "dashboard was not inverted",
            )
        elif layout in ("floating", "floating-tui", "wide", "wide-new-tab"):
            floated = agent if layout == "floating" else dashboard
            lifecycle["action"]("toggle-pane-embed-or-floating", "--pane-id", floated)
            lifecycle["wait_for"](
                lifecycle["panes"],
                lambda panes: panes[floated]["is_floating"],
                f"{floated} did not become floating",
            )
        lifecycle["wait_for_screen"](dashboard, "Loaded 0 item(s).")
        pid_files = [tmp_path / f"{role}-pids" for role in ("dashboard", "assistant")]
        pids = [int(file.read_text()) for file in pid_files]
        if layout == "wide-new-tab":
            os.write(original, b"\x0fd")  # Ctrl+O, then d
            lifecycle["wait_for"](
                lifecycle["focused_clients"],
                lambda clients: not clients,
                "last client did not detach",
            )
        fd, client = lifecycle["attach"]()
        if layout in ("assistant", "tui"):
            lifecycle["approve_move"](fd)
        layout_warning = b"Warning: TUI is not above the assistant"
        if layout == "wide-foreign":
            lifecycle["wait_for"](
                lambda: lifecycle["client_output"].get(fd, b""),
                lambda output: layout_warning in output,
                "foreign dashboard layout did not produce a warning",
            )
            lifecycle["wait_for"](
                lifecycle["focused_clients"],
                lambda clients: clients.get(client) in {dashboard, agent},
                "returning client did not stay attached to the dashboard tab",
            )
        else:
            assert lifecycle["dashboard_split"]() == (dashboard, agent)
            if layout == "wide-new-tab":
                lifecycle["wait_for"](
                    lifecycle["focused_clients"],
                    lambda clients: clients.get(client) == dashboard,
                    "returning client did not focus the restored dashboard",
                )
        lifecycle["filter_items"](dashboard)
        current = lifecycle["panes"]()
        assert current.keys() == {dashboard, agent, *other_panes}
        assert {k: current[k]["tab_id"] for k in other_panes} == other_panes
        assert not any(pane["exited"] for pane in current.values())
        assert current[dashboard]["tab_name"] == current[agent]["tab_name"] == "dashboard"
        if layout == "wide-foreign":
            assert current[dashboard]["tab_id"] == current[agent]["tab_id"]
            assert current[dashboard]["pane_x"] != current[agent]["pane_x"]
            assert not any(
                pane[flag]
                for pane in current.values()
                for flag in ("is_floating", "is_fullscreen", "is_suppressed", "is_held")
            )
        else:
            assert b"Warning:" not in lifecycle["client_output"].get(fd, b"")
        assert [int(file.read_text()) for file in pid_files] == pids
        for pid in pids:
            os.kill(pid, 0)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("missing_assistant", [False, True], ids=["tiled", "floating"])
def test_reattach_warns_but_preserves_extra_panes_when_user_tab_id_diverges(
    tmp_path, missing_assistant
):
    with _shared_socket_dir() as sockets, dashboard_restart(tmp_path, sockets) as lifecycle:
        _, dashboard, assistant = lifecycle["launch_dashboard"]()
        lifecycle["wait_for_screen"](dashboard, "Loaded 0 item(s).")
        action, panes = lifecycle["action"], lifecycle["panes"]
        dashboard_tab = panes()[dashboard]["tab_id"]
        if missing_assistant:
            action("close-pane", "-p", assistant)
        floating = ["--floating"] if missing_assistant else []
        shell = action(
            "new-pane", "--tab-id", str(dashboard_tab), "--name", "draft", *floating
        ).strip()
        lifecycle["wait_for_screen"](shell, _SHELL_READY.rstrip())
        lifecycle["type_in"](shell, 'draft="keep me"', enter=True)
        closed_tab = action("new-tab", "--name", "to-close").strip()
        action("new-tab", "--name", "user")
        action("new-tab", "--name", "project")
        action("close-tab-by-id", closed_tab)
        before = {pane_id: p["tab_id"] for pane_id, p in panes().items()}
        user = next(p for p in panes().values() if p["tab_name"] == "user")
        assert user["tab_id"] != user["tab_position"]
        if not missing_assistant:
            action("toggle-fullscreen", "--pane-id", dashboard)
            assert panes()[dashboard]["is_fullscreen"]

        fd, client = lifecycle["attach"]()
        lifecycle["approve_move"](fd)
        lifecycle["wait_for"](
            lambda: lifecycle["client_output"].get(fd, b""),
            lambda output: any(
                b"Warning: Dashboard cleanup skipped:" in line
                and b"Zellij tab ID differs from its position" in line
                for line in output.splitlines()
            ),
            "returning client did not receive a cleanup warning about the tab ID/position mismatch",
        )
        lifecycle["wait_for"](
            lifecycle["focused_clients"],
            lambda clients: clients.get(client) == dashboard,
            "returning client did not stay attached and focus the original dashboard",
        )
        current = lifecycle["wait_for"](
            panes,
            lambda panes: (
                dashboard in panes
                and not panes[dashboard]["is_fullscreen"]
                and (not missing_assistant or bool(panes.keys() - before.keys()))
            ),
            "dashboard remained fullscreen or its missing assistant was not restored",
        )
        for pane_id, tab_id in before.items():
            assert current[pane_id]["tab_id"] == tab_id
            assert not current[pane_id]["exited"]
        if missing_assistant:
            (restored,) = current.keys() - before.keys()
            assert current[restored]["title"] == "workdash assistant"
            assert is_vertical_tiled_split(current[dashboard], current[restored])
            lifecycle["wait_for_screen"](restored, _SHELL_READY.rstrip())
        lifecycle["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
        lifecycle["wait_for_screen"](shell, "DRAFT:keep me", whole_line=True)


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
@pytest.mark.parametrize("startup", ["managed", "default", "inherited", "shell-override", "bashrc"])
@pytest.mark.parametrize("repeat", range(2))
def test_dashboard_and_assistant_use_the_address_in_an_existing_zellij_session(
    tmp_path, startup, repeat
):
    with dashboard_in_existing_session(tmp_path, startup):
        pass


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("startup", ["custom", "default"])
@pytest.mark.parametrize("repeat", range(2))
def test_quitting_dashboard_allows_a_new_host_from_its_shell(tmp_path, startup, repeat):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with dashboard_in_existing_session(tmp_path, startup) as (action, name, address, tui, _):
        pane_id = f"terminal_{tui['id']}"
        action("send-keys", "--pane-id", pane_id, "q")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            screen = action("dump-screen", "--pane-id", pane_id)
            if _SHELL_READY.rstrip() in screen:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"The dashboard did not return to a shell: {screen}")
        with pytest.raises(WorkdashControlError) as stopped:
            WorkdashControlClient(address).dashboard_session(timeout=1)
        assert stopped.value.code == "server_unreachable"

        new_address = _free_dashboard_address()
        assert new_address != address
        action("write-chars", "--pane-id", pane_id, f"workdash --host {new_address}")
        action("send-keys", "--pane-id", pane_id, "Enter")
        client = WorkdashControlClient(new_address)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                assert client.dashboard_session(timeout=1) == name
            except WorkdashControlError as error:
                assert error.code == "server_unreachable"
                time.sleep(0.1)
            else:
                break
        else:
            pytest.fail(action("dump-screen", "--pane-id", pane_id))


@contextmanager
def dashboard_in_existing_session(tmp_path, startup, *, default_address=None):
    from workdash.config import AgentConfig, WorkdashConfig, save_config
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    zellij = shutil.which("zellij")
    sockets = _shared_socket_dir()
    address = _free_dashboard_address()
    # Exercise the default lookup without running a server on the user's actual default port.
    if startup == "default":
        default_address = address
    default_port = int(default_address.split(":")[1]) if default_address else 0
    name = (
        _session_name_for_address(address)
        if startup == "managed"
        else f"project-{uuid.uuid4().hex}"
    )
    assistant_host = tmp_path / "assistant-host"
    assistant_info = tmp_path / "assistant-info"
    check_info = tmp_path / "check-info"
    agent = tmp_path / "agent"
    agent.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, time\n"
        "from pathlib import Path\n"
        f"Path({str(assistant_host)!r}).write_text(os.environ.get('WORKDASH_HOST', '<unset>'))\n"
        f"if Path({str(check_info)!r}).exists():\n"
        f"    with open({str(assistant_info)!r}, 'w') as out:\n"
        "        subprocess.run(['workdash', 'info'], stdout=out, check=True)\n"
        "time.sleep(60)\n"
    )
    agent.chmod(0o755)
    script = tmp_path / "workdash"
    script.write_text(
        f"#!{sys.executable}\n"
        "from pathlib import Path\n"
        "import workdash.workdash as cli\n"
        "import workdash.control.httpserver.app as app\n"
        "import workdash.control.session as control\n"
        f"control.SERVER_PORT = {default_port}\n"
        f"app.SERVER_LOG_PATH = Path({str(tmp_path / 'workdash.log')!r})\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main())\n"
    )
    script.chmod(0o755)
    home = _temporary_home(tmp_path)
    save_config(
        WorkdashConfig(
            github_username="test",
            open_command="xdg-open",
            analysis_viewer={"command": "workdash view", "format": "markdown", "needs_pane": True},
            agents={"agent": AgentConfig(launch=str(agent))},
            conversational_agent="agent",
            repositories=("owner/repo",),
            workdir=str(tmp_path),
            todo_repository="test/todos",
        ),
        Path(home) / ".config/workdash/config.json",
    )
    if startup in ("managed", "inherited"):
        # Startup must work even when the session hints directory cannot be created.
        (Path(home) / ".config/workdash/sessions").touch()
    config = tmp_path / "config.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG)
    env = {
        **os.environ,
        "TERM": "xterm-256color",
        "HOME": home,
        "SHELL": "/bin/sh",
        "ZELLIJ_CONFIG_FILE": str(config),
        "ZELLIJ_SOCKET_DIR": sockets.name,
        "XDG_CACHE_HOME": str(tmp_path / "cache"),
        "PS1": _SHELL_READY,
        "PATH": f"{tmp_path}:{os.environ['PATH']}",
    }
    if startup == "bashrc":
        env["SHELL"] = "/bin/bash"
        config.write_text(ZELLIJ_TEST_CONFIG + '\ndefault_shell "/bin/sh"\n')
        wrong_address = _free_dashboard_address()
        assert wrong_address != address
        (Path(home) / ".bashrc").write_text(f"export WORKDASH_HOST={wrong_address}\n")
    env.pop("WORKDASH_HOST", None)
    if startup in ("managed", "inherited"):
        env["WORKDASH_HOST"] = address
    elif startup == "shell-override":
        env["WORKDASH_HOST"] = _free_dashboard_address()
        assert env["WORKDASH_HOST"] != address
    pid, fd = _start_dashboard_terminal(zellij, env, "--session", name)
    sessions = [(name, pid, fd)]

    def action(*args):
        return subprocess.check_output(
            [zellij, "--session", name, "action", *args], env=env, text=True, timeout=5
        )

    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        if startup == "managed":
            wrapper_pid, wrapper_fd = _start_dashboard_terminal(script, env, "--debug")
            sessions.append((name, wrapper_pid, wrapper_fd))
        else:
            command = "workdash"
            if startup in ("custom", "bashrc"):
                command = f"workdash --host {address}"
            elif startup == "shell-override":
                command = f"WORKDASH_HOST={address} workdash"
            action("write-chars", command)
            action("send-keys", "Enter")
        deadline = time.monotonic() + 15
        client = WorkdashControlClient(address)
        while time.monotonic() < deadline:
            try:
                result = client.request("info")
            except WorkdashControlError:
                time.sleep(0.1)
                continue
            panes = {
                p["title"]: p
                for p in json.loads(action("list-panes", "--json", "--all"))
                if p["tab_name"] == "dashboard" and not p["is_plugin"]
            }
            tui = panes.get("workdash tui")
            assistant = panes.get("workdash assistant")
            if (
                tui
                and assistant
                and is_vertical_tiled_split(tui, assistant)
                and assistant_host.exists()
            ):
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"dashboard and configured assistant did not start at {address}")
        assert result["session"] == name
        assert assistant_host.read_text() == address
        yield action, name, address, tui, assistant
    finally:
        _cleanup_sessions(zellij, env, sessions)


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
        "raise SystemExit(cli.main(['--persistent-pane']))\n"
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
    tmp_path, *, duplicate_tab=False, new_last_input=False, last_detach=False
):
    from workdash.control.client import WorkdashControlClient, WorkdashControlError

    zellij = shutil.which("zellij")
    address = _free_dashboard_address()
    name = _session_name_for_address(address)
    env = os.environ.copy()
    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID", "XDG_CONFIG_HOME"):
        env.pop(key, None)
    dashboard = tmp_path / "dashboard.py"
    dashboard.write_text(
        "import workdash.workdash as cli\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
        "raise SystemExit(cli.main(['--persistent-pane']))\n"
    )
    layout = tmp_path / "return.kdl"
    work_tab = "dashboard" if duplicate_tab else "other"
    layout.write_text(
        f'session_name "{name}"\nlayout {{\n'
        f' tab name="{work_tab}" focus=true {{ pane name="work shell" command="/bin/sh"; }}\n'
        ' tab name="dashboard" split_direction="horizontal" {\n'
        f'  pane name="workdash tui" command="{sys.executable}" {{ args "{dashboard}"; }}\n'
        '  pane name="workdash assistant" command="/bin/sh" focus=true\n'
        " }\n}\n"
    )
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
        SHELL="/bin/sh",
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
        wait_for_client_on_pane(dashboard_pane, client=client_id)
        os.write(fd, b"/")
        wait_for_screen(dashboard_pane, "Filter items by type")
        os.write(fd, b"FOCUSED_INPUT_PROOF")
        wait_for_screen(dashboard_pane, "FOCUSED_INPUT_PROOF")
        clients = action("list-clients").stdout.splitlines()[1:]
        assert any(line.split()[:2] == [returning_client, work_pane] for line in clients)
        os.write(returning_fd, b"printf 'NEW_CLIENT_%s\\n' INPUT_PROOF\n")
        wait_for_screen(work_pane, "NEW_CLIENT_INPUT_PROOF")

    returning_fd = returning_client = None
    try:
        pid, fd = start_terminal(output, zellij, "--layout", str(layout))
        sessions.append((name, pid, fd))
        dashboard_client = WorkdashControlClient(address)
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                assert dashboard_client.dashboard_session(timeout=1) == name
                break
            except WorkdashControlError as error:
                if error.code != "server_unreachable":
                    raise
                time.sleep(0.1)
        else:
            pytest.fail(f"dashboard did not start: {output[-4000:]!r}")
        panes = wait_for(lambda ps: any(p["title"] == "workdash tui" for p in ps))
        pane = next(p for p in panes if not p["is_plugin"] and p["title"] == "workdash tui")
        other = next(p for p in panes if not p["is_plugin"] and p["title"] == "work shell")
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
@pytest.mark.parametrize("stale_terminal_size", [False, True])
@pytest.mark.parametrize("duplicate_tab", [False, True])
def test_attach_running_dashboard_focuses_its_pane(
    tmp_path, monkeypatch, stale_terminal_size, duplicate_tab
):
    if stale_terminal_size:
        monkeypatch.setenv("COLUMNS", "80")
        monkeypatch.setenv("LINES", "24")
    else:
        monkeypatch.delenv("COLUMNS", raising=False)
        monkeypatch.delenv("LINES", raising=False)
    with running_dashboard_return(tmp_path, duplicate_tab=duplicate_tab) as dashboard:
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
