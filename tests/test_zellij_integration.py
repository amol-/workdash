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
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
import uuid
from contextlib import ExitStack, closing, contextmanager, nullcontext, suppress
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from zellij_test_teardown import (
    live_processes,
    reap_owned_zellij_processes,
    teardown_zellij_sessions,
    zellij_cache_dir,
    zellij_resurrection_stops,
)
from zellij_test_teardown import private_zellij_socket_dir as _private_socket_dir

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
    interrupted = False

    def defer_interrupt(signum, frame):
        nonlocal interrupted
        interrupted = True

    # Defer Ctrl+C until both session teardown and PTY disposal finish.
    previous_handler = signal.signal(signal.SIGINT, defer_interrupt)
    try:
        teardown_zellij_sessions(
            zellij,
            env,
            ((name, pid) for name, pid, _ in sessions),
            previously_owned=previously_owned,
        )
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


class _SharedSocketDir:
    """Handle to the one socket dir shared by the whole pytest session.

    Cleanup is a no-op: the run reaper owns the directory and its server.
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
    with zellij_cache_dir() as cache, monkeypatch.context() as env:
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
        monkeypatch.setattr(
            "zellij_test_teardown.read_linux_process",
            lambda path: SimpleNamespace(parent=1, pgid=1, started=1),
        )
        monkeypatch.setattr(Path, "read_bytes", lambda path: b"/bin/sleep\x00120\0")
    monkeypatch.setattr(os, "kill", kill)
    fd = os.open(os.devnull, os.O_RDONLY)
    _cleanup_sessions("zellij", env, [(socket.name, os.getpid(), fd)])
    kill.assert_not_called()


def test_zellij_cleanup_follows_only_matching_recorded_processes(tmp_path, monkeypatch):
    session = "test-session"
    started = ("Mon", "Jan", "1", "00:00:00", "2024")
    shim, child, reused_pid, unrelated_child, replaced_at_signal = range(12345, 12350)
    live = {
        shim: f"{shim} 1 {shim} S Mon Jan 1 00:00:00 2024 shim",
        child: f"{child} {shim} {shim} S Mon Jan 1 00:00:00 2024 child",
        reused_pid: f"{reused_pid} 1 {reused_pid} S Mon Jan 1 00:00:00 2025 unrelated",
        unrelated_child: f"{unrelated_child} {reused_pid} {reused_pid} S Mon Jan 1 00:00:00 2024 child",
        replaced_at_signal: f"{replaced_at_signal} 1 1 S Mon Jan 1 00:00:00 2024 pane",
    }

    def run(command, **kwargs):
        stdout = ""
        if "-p" in command:
            pid = int(command[command.index("-p") + 1])
            if pid == replaced_at_signal:
                live[pid] = f"{pid} 1 1 S Mon Jan 1 00:00:00 2025 replacement"
            stdout = live[pid].rsplit(" ", 1)[0]
        elif "ucomm=" in command:
            stdout = "\n".join(live.values())
        return subprocess.CompletedProcess(command, 0, stdout)

    for module in ("zellij_test_teardown", "capture.zellij_teardown"):
        monkeypatch.setattr(f"{module}.sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(os, "kill", lambda pid, sig: live.pop(pid))
    _cleanup_sessions(
        "zellij",
        {"ZELLIJ_SOCKET_DIR": str(tmp_path)},
        [(session, os.getpid(), os.open(os.devnull, os.O_RDONLY))],
        previously_owned={
            (pid, started): session for pid in (shim, reused_pid, replaced_at_signal)
        },
    )
    assert set(live) == {reused_pid, unrelated_child, replaced_at_signal}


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
        elif "-p" in command:
            assert command[command.index("-p") + 1] == str(pid)
            stdout = f"{pid} 1 1 S Mon Jan 1 00:00:00 2024\n"
        elif (timeout_at == "initial-discovery" and elapsed < 5) or (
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

    for module in ("zellij_test_teardown", "capture.zellij_teardown"):
        monkeypatch.setattr(f"{module}.sys", SimpleNamespace(platform="darwin"))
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
        assert killed and elapsed == pytest.approx(5)
        return
    if error is not None:
        assert error.value is timeouts[-1]
    if timeout_at == "persistent":
        assert len(timeouts) > 1
        assert elapsed == pytest.approx(5)
        assert not killed and not verified
    elif timeout_at == "initial-discovery":
        assert len(timeouts) > 2
        assert sum(timeout.timeout for timeout in timeouts) == pytest.approx(5)
        assert not deleted
        assert killed and verified
    else:
        assert len(timeouts) == 1
        assert killed and verified
        if timeout_at == "kill":
            assert elapsed < 5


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
        for _ in range(2):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            assert port not in ports
            ports.append(port)
            name = f"workdash-{port}"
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
@pytest.mark.parametrize(
    "group, tab_name", [("project", "project"), ("dashboard", "workdash group: dashboard")]
)
def test_launch_pane_and_wait_blocks_until_the_pane_command_exits_in_its_group_tab(
    tmp_path, zellij_socket_dir, monkeypatch, group, tab_name
):
    from workdash.launcher import find_zellij_pane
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

        (initial_pane,) = zellij_client.list_workdash_panes(name)
        # The call returns only once the pane command has run to completion.
        ran = wait_for('echo ran > ran.txt; printf "%s" "$ZELLIJ_SESSION_ID" > session-id', None)
        assert (ran / "ran.txt").read_text().strip() == "ran"
        monkeypatch.setenv("ZELLIJ_SESSION_NAME", name)
        monkeypatch.setenv("ZELLIJ_SESSION_ID", (ran / "session-id").read_text())
        monkeypatch.setenv("ZELLIJ_PANE_ID", str(initial_pane["id"]))

        # The pane closes on exit, so the tab is inspected while the pane still runs.
        release = tmp_path / "release"
        grouped = []
        thread = threading.Thread(
            target=lambda: grouped.append(
                wait_for(
                    f"while [ ! -e {release} ]; do sleep 0.05; done; echo grouped > grouped.txt",
                    group,
                    reported.append,
                )
            )
        )
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                if reported:
                    pane_id = reported[0]
                    pane = find_zellij_pane(zellij_client.list_workdash_panes(name), pane_id)
                    if pane is not None:
                        break
                time.sleep(0.1)
            else:
                pytest.fail("the grouped pane did not report its start")
            assert pane["tab_name"] == tab_name
            assert pane["tab_id"] != initial_pane["tab_id"]
            assert reported == [pane_id]
            assert thread.is_alive()
        finally:
            release.touch()
            thread.join(20)
        assert not thread.is_alive()
        assert reported == [pane_id, None]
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
            return bytes(output)
    pytest.fail(f"Zellij did not render {marker!r}; PTY: {output[-4000:]!r}")


@contextmanager
def _start_live_zellij_session(
    session_env, config, *, name=None, width=120, debug=False, layout=None
):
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
    name = name or f"workdash-pane-test-{uuid.uuid4().hex[:8]}"
    pid, fd = pty.fork()
    if pid == 0:
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", 40, width, 0, 0))
        command = [zellij]
        if debug:
            command.append("--debug")
        if layout is None:
            command.extend(["--session", name])
        else:
            command.extend(["--layout-string", layout, "attach", "--create", name])
        os.execve(zellij, command, env)
    try:
        _wait_for_initial_pty_output(fd, _SHELL_READY.encode(), timeout=15)
        yield name, fd
    finally:
        _cleanup_sessions(zellij, env, [(name, pid, fd)])


@contextmanager
def live_zellij_session(monkeypatch, *, config=None, name=None):
    """A uniquely-named session on the shared per-session Zellij server."""
    with _shared_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config, name=name) as (session, _):
            yield session


@contextmanager
def private_live_zellij_session(monkeypatch, *, config=None, width=120, name=None):
    """A uniquely-named session on a private per-test Zellij server."""
    with _private_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config, width=width, name=name) as (
            session,
            _,
        ):
            yield session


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


def _workdash_plugin_panes(panes: list[dict[str, object]]) -> list[dict[str, object]]:
    return [
        pane
        for pane in panes
        if pane.get("is_plugin") and str(pane.get("plugin_url") or "").endswith("/workdash.wasm")
    ]


def _select_workdash_plugin_prompt(run):
    """Select the native permission pane after actions that move Zellij focus."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        listing = run("list-panes", "--json", "--all")
        plugins = _workdash_plugin_panes(json.loads(listing.stdout))
        if plugins:
            [plugin] = plugins
            break
        time.sleep(0.1)
    else:
        pytest.fail("Workdash plugin did not start")
    plugin_id = f"plugin_{plugin['id']}"
    clients = run("list-clients").stdout.splitlines()[1:]
    if not any(row.split()[1:2] == [plugin_id] for row in clients):
        focus = run("focus-pane-id", plugin_id)
        assert focus.returncode == 0, focus
    _wait_for_plugin_permission_prompt(lambda *args, check: run(*args))


def _wait_for_plugin_permission_prompt(action) -> None:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        dump = action("dump-screen", check=False)
        if "asks permission" in dump.stdout and "workdash.wasm" in dump.stdout:
            return
        time.sleep(0.1)
    pytest.fail(
        f"Zellij did not show the first-use plugin permission prompt; "
        f"dump-screen exit={dump.returncode}, stdout={dump.stdout!r}, stderr={dump.stderr!r}"
    )


def _approve_workdash_plugin(run):
    """Set up a permission-ready dashboard for tests of other interactions."""
    _select_workdash_plugin_prompt(run)
    approved = run("write-chars", "y")
    assert approved.returncode == 0, approved
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        listing = run("list-panes", "--json", "--all")
        if any(p["is_suppressed"] for p in _workdash_plugin_panes(json.loads(listing.stdout))):
            return
        time.sleep(0.1)
    pytest.fail("Workdash plugin did not hide after approval")


def _assert_workdash_plugin_hidden(zellij_client, session: str) -> int:
    """The plugin stays loaded after a call; it must end hidden and unfocused."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        panes = zellij_client.load_zellij_panes(session)
        plugins = _workdash_plugin_panes(panes)
        if len(plugins) == 1 and plugins[0]["is_suppressed"] and not plugins[0]["is_focused"]:
            return plugins[0]["id"]
        time.sleep(0.1)
    pytest.fail(f"Expected one hidden Workdash plugin pane, got {plugins!r}")


def _assert_workdash_plugin_gone(zellij_client, session: str) -> None:
    """A denied prompt leaves no Workdash plugin pane."""
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        panes = zellij_client.load_zellij_panes(session)
        if not _workdash_plugin_panes(panes):
            return
        time.sleep(0.1)
    panes = zellij_client.load_zellij_panes(session)
    assert not _workdash_plugin_panes(panes)


@pytest.mark.private_zellij_server
def test_workdash_layout_preserves_configured_background_plugins(tmp_path, monkeypatch):
    from workdash.launcher import _zellij_startup_layout
    from workdash.launcher import zellij as zellij_client

    config = tmp_path / "zellij.kdl"
    config.write_text(ZELLIJ_TEST_CONFIG + 'load_plugins { "zellij:strider"; }\n')
    layout = _zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, config, layout=layout) as (name, _),
    ):
        panes = zellij_client.load_zellij_panes(name)
        assert len(_workdash_plugin_panes(panes)) == 1
        assert any(pane.get("plugin_url") == "zellij:strider" for pane in panes)


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("preexisting_tab", [False, True], ids=["new-tab", "existing-tab"])
def test_move_live_panes_to_group_tab_keeps_the_pane_processes_running(
    tmp_path, monkeypatch, preexisting_tab
):
    from workdash.launcher import _zellij_startup_layout, find_zellij_pane
    from workdash.launcher import zellij as zellij_client

    layout = _zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, fd),
    ):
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

        # Zellij needs input from the attached client before CLI focus targets it.
        os.write(fd, b" ")

        panes = zellij_client.load_zellij_panes(name)
        assert {pane["tab_name"] for pane in panes} == {"dashboard"}
        [plugin] = _workdash_plugin_panes(panes)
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
        other_tab_id = int(action("new-tab", "--name=other", "--no-focus").stdout)
        other_terminal = next(
            pane
            for pane in zellij_client.load_zellij_panes(name)
            if pane["tab_id"] == other_tab_id and not pane["is_plugin"]
        )
        focused_pane = f"terminal_{other_terminal['id']}"
        action("focus-pane-id", focused_pane)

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
        _select_workdash_plugin_prompt(action)
        action("write-chars", "y")
        thread.join(timeout=20)

        assert not thread.is_alive()
        assert "error" not in outcome
        moved = outcome["result"]
        assert isinstance(moved, dict)
        assert moved["tab_name"] == "project"
        assert json.loads(action("current-tab-info", "--json").stdout)["tab_id"] == plugin["tab_id"]
        panes = zellij_client.load_zellij_panes(name)
        assert {pane["tab_name"] for pane in panes} == {"dashboard", "project", "other"}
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
        plugin_id = _assert_workdash_plugin_hidden(zellij_client, name)
        assert plugin_id == plugin["id"]
        request = json.dumps(
            {
                "command": "move_panes",
                "pane_ids": moved["pane_ids"],
                "target_tab_id": plugin["tab_id"],
            }
        )

        def pipe(payload, *, pipe_name=f"workdash:plugin_{plugin_id}"):
            return subprocess.run(
                [
                    zellij,
                    "--session",
                    name,
                    "pipe",
                    "--name",
                    pipe_name,
                    "--",
                    payload,
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=True,
                timeout=5,
            ).stdout

        env = {**os.environ, "TERM": "xterm-256color"}
        second, second_fd = _start_dashboard_terminal(zellij, env, "attach", name)
        try:
            deadline = time.monotonic() + 10
            while len(action("list-clients").stdout.splitlines()[1:]) != 2:
                assert time.monotonic() < deadline, "second terminal did not attach"
                time.sleep(0.1)
            assert pipe(request + "\n", pipe_name=f"workdash:plugin_{plugin_id}0") == ""
            reply = pipe(request)
            assert reply.endswith("\n")
            assert len(reply.splitlines()) == 1
            assert json.loads(reply) == {"ok": False, "error": "invalid_request"}
            assert _assert_workdash_plugin_hidden(zellij_client, name) == plugin_id
            panes = zellij_client.load_zellij_panes(name)
            assert all(
                find_zellij_pane(panes, pane_id)["tab_name"] == "project"
                for pane_id in moved["pane_ids"]
            )

            reply = pipe(request + "\n")
        finally:
            os.close(second_fd)
            if client := live_processes().get(second):
                reap_owned_zellij_processes({(second, client.started): name})
            os.waitpid(second, os.WNOHANG)
        assert reply == '{"ok":true}\n'
        assert _assert_workdash_plugin_hidden(zellij_client, name) == plugin_id
        panes = zellij_client.load_zellij_panes(name)
        moved_ids = {
            f"terminal_{pane['id']}"
            for pane in panes
            if pane["tab_id"] == plugin["tab_id"] and not pane["is_plugin"]
        }
        assert set(moved["pane_ids"]) <= moved_ids

        action("detach")
        deadline = time.monotonic() + 5
        while action("list-clients").stdout.splitlines()[1:]:
            assert time.monotonic() < deadline, "last client did not detach"
            time.sleep(0.1)
        assert (
            zellij_client.move_live_panes_to_group_tab(
                name, moved["pane_ids"], "project", context="test"
            )
            == moved
        )
        panes = json.loads(action("list-panes", "-a", "-j").stdout)
        project_ids = {
            f"terminal_{pane['id']}"
            for pane in panes
            if pane["tab_name"] == "project" and not pane["is_plugin"]
        }
        assert set(moved["pane_ids"]) <= project_ids
        for _, stop, _ in launches:
            stop.touch()


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("repeat", range(2))
def test_move_live_panes_to_group_tab_can_be_approved_after_dashboard_restart(
    tmp_path, monkeypatch, repeat
):
    from workdash.launcher import find_zellij_pane
    from workdash.launcher import zellij as zellij_client

    with (
        _private_socket_dir() as sockets,
        closing(dashboard_restart(tmp_path, sockets)) as restart,
    ):
        lifecycle = next(restart)
        name = _session_name_for_address(lifecycle["env"]["WORKDASH_HOST"])
        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, lifecycle["env"][key])
        panes = lifecycle["launch_dashboard"]()
        _, agent = panes
        [refused_plugin] = _workdash_plugin_panes(zellij_client.load_zellij_panes(name))

        target_group = "project"

        def move():
            return zellij_client.move_live_panes_to_group_tab(
                name, [agent], target_group, context="test"
            )

        group_tab_id = zellij_client._group_tab_id

        run = subprocess.run

        def deny_before_pipe(command, **kwargs):
            if command[3:4] == ["pipe"]:
                patch.setattr(subprocess, "run", run)
                lifecycle["answer_plugin_prompt"]("n")
                _assert_workdash_plugin_gone(zellij_client, name)
                action = lifecycle["action"]
                action("go-to-tab-name", target_group)
                assert json.loads(action("current-tab-info", "--json"))["name"] == target_group
            return run(command, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(subprocess, "run", deny_before_pipe)
            with pytest.raises(RuntimeError) as error:
                move()
            assert not _workdash_plugin_panes(zellij_client.load_zellij_panes(name))
            assert "closed before permission was approved" in str(error.value)
            assert "press Space there" in str(error.value)
        with pytest.raises(RuntimeError, match="missing required Zellij workdash plugin"):
            move()
        assert (
            find_zellij_pane(zellij_client.load_zellij_panes(name), agent)["tab_name"]
            == "dashboard"
        )

        target_group = "retry-project"
        reopened, _ = lifecycle["reopen_dashboard"](panes)
        lifecycle["close_first_terminal"]((reopened, agent))
        lifecycle["action"]("go-to-tab-name", "dashboard")
        lifecycle["press_key"](b" ")
        response = lifecycle["wait_for"](
            lambda: _workdash_plugin_panes(zellij_client.load_zellij_panes(name)),
            lambda plugins: len(plugins) == 1,
            "dashboard restart did not reload the Workdash plugin",
        )
        [plugin] = response
        assert plugin["id"] != refused_plugin["id"]

        def approve_after_pane_snapshot(*args, **kwargs):
            assert not plugin["is_suppressed"]
            target = group_tab_id(*args, **kwargs)
            # The user selects the restored floating prompt, then answers it before the move.
            lifecycle["action"]("focus-pane-id", f"plugin_{plugin['id']}", check=False)
            lifecycle["answer_plugin_prompt"]("y")
            assert _assert_workdash_plugin_hidden(zellij_client, name) == plugin["id"]
            return target

        monkeypatch.setattr(zellij_client, "_group_tab_id", approve_after_pane_snapshot)
        assert move()["pane_ids"] == [agent]
        assert (
            find_zellij_pane(zellij_client.load_zellij_panes(name), agent)["tab_name"]
            == target_group
        )
        assert _assert_workdash_plugin_hidden(zellij_client, name) == plugin["id"]
        assert (tmp_path / "agent-launches").read_text().splitlines().count(str(tmp_path)) == 1


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_reports_failed_move_after_permission_approval(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    layout = launcher_module._zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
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
        _select_workdash_plugin_prompt(action)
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
        _assert_workdash_plugin_hidden(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_after_tab_closure_refuses_diverged_target(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    layout = launcher_module._zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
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

        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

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
        _select_workdash_plugin_prompt(action)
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
        _assert_workdash_plugin_hidden(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_tab_changes_while_waiting_refuses_diverged_target(
    tmp_path, monkeypatch
):
    from workdash import launcher as launcher_module
    from workdash.launcher import zellij as zellij_client

    layout = launcher_module._zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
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

        monkeypatch.setattr(launcher_module, "_MOVE_PANES_POLL_SECONDS", 0.1)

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
        _select_workdash_plugin_prompt(action)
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
        _assert_workdash_plugin_hidden(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("preexisting_tab", [False, True], ids=["new-tab", "existing-tab"])
def test_move_live_panes_with_visible_approved_plugin(tmp_path, monkeypatch, preexisting_tab):
    from workdash import launcher

    layout = launcher._zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, fd),
    ):
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )

        os.write(fd, b" ")
        _approve_workdash_plugin(action)
        client = launcher.zellij
        plugin_id = _assert_workdash_plugin_hidden(client, name)
        if preexisting_tab:
            action("new-tab", "--name=project", "--no-focus")
        launch = client.launch_pane(
            str(tmp_path),
            ["sleep", "120"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )
        action("focus-pane-id", f"plugin_{plugin_id}")
        [plugin] = _workdash_plugin_panes(client.load_zellij_panes(name))
        assert plugin["id"] == plugin_id and not plugin["is_suppressed"] and plugin["is_focused"]
        assert "asks permission" not in action("dump-screen").stdout
        monkeypatch.setattr(launcher, "_WORKDASH_PLUGIN_TIMEOUT_SECONDS", 1)

        client.move_live_panes_to_group_tab(name, [launch.pane_id], "project", context="test")

        panes = client.load_zellij_panes(name)
        assert launcher.find_zellij_pane(panes, launch.pane_id)["tab_name"] == "project"
        assert [p["id"] for p in _workdash_plugin_panes(panes)] == [plugin_id]


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_pending_permission_requires_retry(tmp_path, monkeypatch):
    from workdash import launcher as launcher_module
    from workdash.launcher import find_zellij_pane
    from workdash.launcher import zellij as zellij_client

    layout = launcher_module._zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
        zellij = shutil.which("zellij")
        assert zellij is not None
        _require_zellij_move_test_support(zellij)

        def action(*args):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            )

        launch = zellij_client.launch_pane(
            str(tmp_path),
            ["sleep", "120"],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )
        _select_workdash_plugin_prompt(action)
        [before] = _workdash_plugin_panes(zellij_client.load_zellij_panes(name))

        def move():
            return zellij_client.move_live_panes_to_group_tab(
                name, [launch.pane_id], "project", context="test"
            )

        with monkeypatch.context() as patch:
            patch.setattr(launcher_module, "_WORKDASH_PLUGIN_TIMEOUT_SECONDS", 0.6)
            with pytest.raises(RuntimeError, match=r"timed out waiting.*approve the prompt.*retry"):
                move()

        panes = zellij_client.load_zellij_panes(name)
        assert find_zellij_pane(panes, launch.pane_id)["tab_name"] == "dashboard"
        [pending] = _workdash_plugin_panes(panes)
        assert pending["id"] == before["id"]
        _approve_workdash_plugin(action)
        assert move()["pane_ids"] == [launch.pane_id]
        panes = zellij_client.load_zellij_panes(name)
        assert find_zellij_pane(panes, launch.pane_id)["tab_name"] == "project"
        assert _assert_workdash_plugin_hidden(zellij_client, name) == before["id"]


def _session_name_for_address(address):
    return f"workdash-{address.rsplit(':', maxsplit=1)[1]}"


@contextmanager
def dashboard_address_recovery(tmp_path, sockets, *, listens=(), implicit_sockets=False):
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    script, env = _dashboard_startup_environment(tmp_path, sockets, listens=listens)
    if implicit_sockets:
        env["XDG_RUNTIME_DIR"] = env.pop("ZELLIJ_SOCKET_DIR")
    original_address = env["WORKDASH_HOST"]
    original_session = _session_name_for_address(original_address)

    def run(*args, launch_env=env, timeout=10):
        return subprocess.run(
            [script, *args], env=launch_env, capture_output=True, text=True, timeout=timeout
        )

    def info(address):
        return run("info", "--host", address, timeout=5)

    def wait_for_dashboard(address, fd=None):
        session = _session_name_for_address(address)
        fd = original_fd if fd is None else fd
        deadline = time.monotonic() + 15
        output = b""
        while True:
            result = info(address)
            if result.returncode == 0 and f"Session: {session}" in result.stdout.splitlines():
                return
            if time.monotonic() >= deadline:
                pytest.fail(
                    f"Dashboard {session} did not start: {result.stdout}{result.stderr}\n{output[-4000:]!r}"
                )
            if select.select([fd], [], [], 0.1)[0]:
                try:
                    output += os.read(fd, 65536)
                except OSError as error:
                    if error.errno != errno.EIO:
                        raise
                    pytest.fail(f"Dashboard {session} terminal exited: {output[-4000:]!r}")

    def start(**overrides):
        launch_env = {**env, **overrides}
        address = launch_env["WORKDASH_HOST"]
        pid, fd = _start_dashboard_terminal(script, launch_env)
        client = (_session_name_for_address(address), pid, fd)
        if overrides:
            cleanup.callback(_cleanup_sessions, zellij, launch_env, [client])
        else:
            original_clients.append(client)
        wait_for_dashboard(address, fd)
        return fd

    def attach():
        pid, fd = _start_dashboard_terminal(zellij, env, "attach", original_session)
        original_clients.append((original_session, pid, fd))
        return fd

    def action(*args):
        return subprocess.run(
            [zellij, "--session", original_session, "action", *args],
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
        pane = f"terminal_{dashboard}"
        deadline = time.monotonic() + 15
        while "Loaded 0 item(s)." not in action("dump-screen", "--pane-id", pane):
            assert time.monotonic() < deadline, "dashboard was not ready for input"
            time.sleep(0.1)
        action("write-chars", "--pane-id", pane, "q")
        deadline = time.monotonic() + 15
        while info(original_address).returncode == 0:
            if time.monotonic() >= deadline:
                pytest.fail("Dashboard did not quit after pressing q")
            time.sleep(0.1)

        deadline = time.monotonic() + 10
        while _SHELL_READY.strip() not in action("dump-screen", "--pane-id", pane):
            assert time.monotonic() < deadline, "dashboard did not return to its shell"
            time.sleep(0.1)
        remaining = terminal_panes()
        assert remaining.keys() == panes.keys()
        return dashboard, remaining

    original_clients = []
    with ExitStack() as cleanup:
        cleanup.callback(_cleanup_sessions, zellij, env, original_clients)
        original_fd = start()
        yield {
            "env": env,
            "run": run,
            "info": info,
            "start": start,
            "attach": attach,
            "original_fd": original_fd,
            "wait_for_dashboard": wait_for_dashboard,
            "action": action,
            "terminal_panes": terminal_panes,
            "quit_dashboard": quit_dashboard,
        }


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_same_named_dashboard_in_another_zellij_instance_is_not_attached(tmp_path):
    with (
        _private_socket_dir() as sockets,
        _private_socket_dir() as other_sockets,
        dashboard_address_recovery(tmp_path, sockets) as dashboard,
    ):
        dashboard["quit_dashboard"]()
        dashboard["start"](ZELLIJ_SOCKET_DIR=other_sockets, XDG_CACHE_HOME=f"{other_sockets}/cache")
        result = dashboard["run"]()
        address = dashboard["env"]["WORKDASH_HOST"]
        assert result.returncode == 1, result
        assert "different Zellij session instance" in result.stderr
        assert _session_name_for_address(address) in result.stderr
        assert address in result.stderr


@pytest.mark.private_zellij_server
def test_plugin_recovery_waits_in_a_work_tab_before_first_keystroke(tmp_path, monkeypatch):
    from workdash import launcher

    with (
        _private_socket_dir() as sockets,
        dashboard_address_recovery(tmp_path, sockets) as dashboard,
    ):
        action = dashboard["action"]

        def panes():
            return json.loads(action("list-panes", "--json", "--all", "--tab"))

        [dashboard_pane] = [p for p in panes() if p["title"] == "workdash tui"]
        dashboard_tab = dashboard_pane["tab_id"]
        [original] = _workdash_plugin_panes(panes())
        action("close-pane", "-p", f"plugin_{original['id']}")
        action("new-tab", "--name", "other-work")
        with pytest.raises(subprocess.CalledProcessError) as error:
            action("current-tab-info", "--json")
        assert "No active tab found for current client" in error.value.stderr

        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, dashboard["env"][key])
        monkeypatch.setenv("ZELLIJ_PANE_ID", str(dashboard_pane["id"]))
        run = Mock(wraps=launcher._run_launch_command)
        monkeypatch.setattr(launcher, "_run_launch_command", run)
        name = _session_name_for_address(dashboard["env"]["WORKDASH_HOST"])
        with launcher.zellij.prepare_dashboard_session(name):
            deadline = time.monotonic() + 10
            while sum("current-tab-info" in call.args[0] for call in run.call_args_list) < 2:
                assert time.monotonic() < deadline, "recovery did not wait on the work tab"
                time.sleep(0.05)
            assert not any("launch-plugin" in call.args[0] for call in run.call_args_list)
            assert not _workdash_plugin_panes(panes())

            action("go-to-tab-by-id", str(dashboard_tab))
            deadline = time.monotonic() + 10
            while not (plugins := _workdash_plugin_panes(panes())):
                assert time.monotonic() < deadline, "plugin did not recover without a keystroke"
                time.sleep(0.05)

        [recovered] = plugins
        assert recovered["tab_id"] == dashboard_tab
        assert not any("list-clients" in call.args[0] for call in run.call_args_list)


@pytest.mark.private_zellij_server
def test_plugin_recovery_requires_a_key_after_clicking_dashboard(tmp_path, monkeypatch):
    from workdash import launcher

    with (
        _private_socket_dir() as sockets,
        dashboard_address_recovery(tmp_path, sockets) as dashboard,
    ):
        action = dashboard["action"]

        def panes():
            return json.loads(action("list-panes", "--json", "--all", "--tab"))

        [dashboard_pane] = [p for p in panes() if p["title"] == "workdash tui"]
        [original] = _workdash_plugin_panes(panes())
        action("close-pane", "-p", f"plugin_{original['id']}")
        work_tab = int(action("new-tab", "--name", "other-work"))
        second_fd = dashboard["attach"]()
        _wait_for_initial_pty_output(second_fd, b" dashboard ", timeout=10)
        os.write(dashboard["original_fd"], b" ")
        _wait_for_initial_pty_output(
            dashboard["original_fd"], _SHELL_READY.encode() + b" ", timeout=10
        )
        tabs = json.loads(action("list-tabs", "--json"))
        [work] = [tab for tab in tabs if tab["tab_id"] == work_tab]
        assert len(work["other_focused_clients"]) == 2, "both clients must start on the work tab"

        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, dashboard["env"][key])
        monkeypatch.setenv("ZELLIJ_PANE_ID", str(dashboard_pane["id"]))
        run = Mock(wraps=launcher._run_launch_command)
        monkeypatch.setattr(launcher, "_run_launch_command", run)
        name = _session_name_for_address(dashboard["env"]["WORKDASH_HOST"])
        with launcher.zellij.prepare_dashboard_session(name):
            # The dashboard is the first tab after the " Zellij (<session>) " prefix.
            column = len(name) + 13
            os.write(second_fd, f"\x1b[<0;{column};1M\x1b[<0;{column};1m".encode())
            deadline = time.monotonic() + 10
            while True:
                tabs = json.loads(action("list-tabs", "--json"))
                [tab] = [t for t in tabs if t["tab_id"] == dashboard_pane["tab_id"]]
                if tab["other_focused_clients"]:
                    break
                assert time.monotonic() < deadline, ("click did not select the dashboard", tabs)
                time.sleep(0.05)

            polls = sum("current-tab-info" in call.args[0] for call in run.call_args_list)
            while (
                sum("current-tab-info" in call.args[0] for call in run.call_args_list) < polls + 2
            ):
                assert time.monotonic() < deadline, "recovery did not poll after the click"
                time.sleep(0.05)
            assert json.loads(action("current-tab-info", "--json"))["tab_id"] == work_tab
            assert not any("launch-plugin" in call.args[0] for call in run.call_args_list)
            assert not _workdash_plugin_panes(panes()), "click alone must not trigger recovery"

            os.write(second_fd, b" ")
            deadline = time.monotonic() + 10
            while not (plugins := _workdash_plugin_panes(panes())):
                assert time.monotonic() < deadline, "plugin did not recover after pressing Space"
                time.sleep(0.05)
            [recovered] = plugins
            assert recovered["tab_id"] == dashboard_pane["tab_id"]
            _select_workdash_plugin_prompt(
                lambda *args: SimpleNamespace(stdout=action(*args), returncode=0)
            )


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("repeat", range(2))
def test_recovered_plugin_stays_in_dashboard_tab_during_second_client_input(
    tmp_path, monkeypatch, repeat
):
    from workdash import launcher

    with (
        _private_socket_dir() as sockets,
        dashboard_address_recovery(tmp_path, sockets) as dashboard,
    ):
        action = dashboard["action"]
        address = dashboard["env"]["WORKDASH_HOST"]

        def panes():
            return json.loads(action("list-panes", "--json", "--all", "--tab"))

        def client_focus():
            return dict(row.split()[:2] for row in action("list-clients").splitlines()[1:])

        pane_id = next(
            p["id"] for p in panes() if p["title"] == "workdash tui" and not p["is_plugin"]
        )
        [original] = _workdash_plugin_panes(panes())
        action("close-pane", "-p", f"plugin_{original['id']}")
        dashboard_tab = next(
            p["tab_id"] for p in panes() if not p["is_plugin"] and p["id"] == pane_id
        )
        action("rename-tab", "--tab-id", str(dashboard_tab), "renamed-dashboard")
        first_tab = int(action("new-tab", "--name", "other-work"))
        [first_id] = client_focus()
        [first_pane] = [p for p in panes() if not p["is_plugin"] and p["tab_id"] == first_tab]

        second_fd = dashboard["attach"]()
        _wait_for_initial_pty_output(second_fd, _SHELL_READY.encode(), timeout=10)
        # Ctrl+t, n opens a tab and makes the second terminal the active client.
        os.write(second_fd, b"\x14n")
        deadline = time.monotonic() + 10
        while True:
            focus = client_focus()
            if len(focus) == 2 and len(set(focus.values())) == 2:
                break
            assert time.monotonic() < deadline, f"clients did not focus distinct panes: {focus}"
            time.sleep(0.1)
        assert next(iter(focus)) == first_id, focus
        assert focus[first_id] == f"terminal_{first_pane['id']}"
        work_tab = json.loads(action("current-tab-info", "--json"))["tab_id"]
        assert work_tab not in {first_tab, dashboard_tab}
        [work] = [p for p in panes() if not p["is_plugin"] and p["tab_id"] == work_tab]
        [second_id] = focus.keys() - {first_id}
        assert focus[second_id] == f"terminal_{work['id']}"
        assert not _workdash_plugin_panes(panes())

        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, dashboard["env"][key])
        monkeypatch.setenv("ZELLIJ_PANE_ID", str(pane_id))
        name = _session_name_for_address(address)
        run = launcher._run_launch_command
        checked_work_tab = threading.Event()
        wrong_placement_closed = threading.Event()
        installed = threading.Event()
        focus_during_launch = []
        placements = []

        def wait_for_active_tab(tab):
            deadline = time.monotonic() + 5
            while json.loads(action("current-tab-info", "--json"))["tab_id"] != tab:
                assert time.monotonic() < deadline, f"tab {tab} did not become active"
                time.sleep(0.05)

        def intervene_at_launch(command, **kwargs):
            if "launch-plugin" in command:
                focus_during_launch.append(client_focus())
                if len(focus_during_launch) == 1:
                    os.write(second_fd, b"x")
                    wait_for_active_tab(work_tab)
                result = run(command, **kwargs)
                [plugin] = _workdash_plugin_panes(panes())
                placements.append(plugin["tab_id"])
                assert client_focus() == focus_during_launch[-1]
                if plugin["tab_id"] == dashboard_tab:
                    installed.set()
                return result
            result = run(command, **kwargs)
            if "current-tab-info" in command and json.loads(result.stdout)["tab_id"] == work_tab:
                checked_work_tab.set()
            if "close-pane" in command:
                wrong_placement_closed.set()
            return result

        monkeypatch.setattr(launcher, "_run_launch_command", intervene_at_launch)
        with launcher.zellij.prepare_dashboard_session(name):
            assert checked_work_tab.wait(10), "recovery did not check the active work tab"
            assert not _workdash_plugin_panes(panes())
            assert client_focus() == focus
            assert dashboard["info"](address).returncode == 0

            os.write(dashboard["original_fd"], b" ")
            wait_for_active_tab(first_tab)
            action("go-to-tab-by-id", str(dashboard_tab))
            wait_for_active_tab(dashboard_tab)
            assert wrong_placement_closed.wait(10), "misdirected plugin was not removed"
            assert not _workdash_plugin_panes(panes())
            assert client_focus() == {**focus, first_id: f"terminal_{pane_id}"}

            os.write(dashboard["original_fd"], b" ")
            assert installed.wait(10), "plugin was not recovered after selecting the dashboard"

        assert placements == [work_tab, dashboard_tab]
        assert focus_during_launch == [{**focus, first_id: f"terminal_{pane_id}"}] * 2
        assert client_focus()[second_id] == focus[second_id]
        [recovered] = _workdash_plugin_panes(panes())
        assert recovered["tab_id"] == dashboard_tab

        action("close-tab", "--tab-id", str(work_tab))
        remaining = panes()
        assert all(p["tab_id"] != work_tab for p in remaining)
        assert dashboard["info"](address).returncode == 0
        assert [(p["id"], p["tab_id"]) for p in _workdash_plugin_panes(remaining)] == [
            (recovered["id"], dashboard_tab)
        ], recovered


@pytest.mark.private_zellij_server
@pytest.mark.parametrize("repeat", range(2))
@pytest.mark.parametrize("interruption", ["detach", "relocate"])
def test_plugin_recovery_follows_the_running_dashboard(tmp_path, monkeypatch, repeat, interruption):
    from workdash import launcher

    with (
        _private_socket_dir() as sockets,
        dashboard_address_recovery(tmp_path, sockets) as dashboard,
    ):
        action = dashboard["action"]
        fd = dashboard["original_fd"]
        address = dashboard["env"]["WORKDASH_HOST"]

        def panes():
            return json.loads(action("list-panes", "--json", "--all", "--tab"))

        [dashboard_pane] = [p for p in panes() if p["title"] == "workdash tui"]
        pane_id = f"terminal_{dashboard_pane['id']}"
        old_tab = dashboard_pane["tab_id"]

        def dashboard_tab():
            return launcher.find_zellij_pane(panes(), pane_id)["tab_id"]

        [original] = _workdash_plugin_panes(panes())
        action("close-pane", "-p", f"plugin_{original['id']}")
        action("focus-pane-id", pane_id)
        os.write(fd, b" ")
        trigger = "launch-plugin"
        if interruption == "relocate":
            work_tab = int(action("new-tab", "--name", "other-work"))
            trigger = "current-tab-info"

        for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
            monkeypatch.setenv(key, dashboard["env"][key])
        monkeypatch.setenv("ZELLIJ_PANE_ID", pane_id)
        run = launcher._run_launch_command
        reached = threading.Event()
        resume = threading.Event()
        detached_launch = []

        def intervene(command, **kwargs):
            if trigger not in command or reached.is_set():
                return run(command, **kwargs)
            if interruption == "relocate":
                result = run(command, **kwargs)
                assert json.loads(result.stdout)["tab_id"] == work_tab
            reached.set()
            assert resume.wait(10), "test did not release recovery"
            if interruption == "detach":
                result = run(command, **kwargs)
                detached_launch.append(result.stdout)
            return result

        monkeypatch.setattr(launcher, "_run_launch_command", intervene)
        with launcher.zellij.prepare_dashboard_session(_session_name_for_address(address)):
            try:
                assert reached.wait(10), f"recovery did not reach {trigger}"
                assert not _workdash_plugin_panes(panes())
                deadline = time.monotonic() + 5
                if interruption == "detach":
                    action("detach")
                    while action("list-clients").splitlines()[1:]:
                        assert time.monotonic() < deadline, "last client did not detach"
                        time.sleep(0.05)
                else:
                    action("focus-pane-id", pane_id)
                    # Ctrl+t, b moves the focused pane to a new tab.
                    os.write(fd, b"\x14b")
                    while dashboard_tab() == old_tab:
                        assert time.monotonic() < deadline, "dashboard did not move to a new tab"
                        time.sleep(0.05)
            finally:
                resume.set()

            deadline = time.monotonic() + 10
            if interruption == "detach":
                while not detached_launch:
                    assert time.monotonic() < deadline, "detached launch did not return"
                    time.sleep(0.05)
                assert detached_launch == [""]
                dashboard["attach"]()
                while not action("list-clients").splitlines()[1:]:
                    assert time.monotonic() < deadline, "client did not reattach"
                    time.sleep(0.05)
                action("focus-pane-id", pane_id)

            while not (plugins := _workdash_plugin_panes(panes())):
                assert time.monotonic() < deadline, "plugin did not recover in the dashboard tab"
                time.sleep(0.05)

        [recovered] = plugins
        assert recovered["tab_id"] == dashboard_tab()
        if interruption == "relocate":
            action("close-tab", "--tab-id", str(old_tab))
            assert _workdash_plugin_panes(panes())[0]["id"] == recovered["id"]
        assert dashboard["info"](address).returncode == 0


@pytest.mark.private_zellij_server
def test_quit_stops_serving_while_plugin_recovery_is_waiting_on_zellij(tmp_path):
    with (
        _private_socket_dir() as sockets,
        contextmanager(dashboard_restart)(tmp_path, sockets) as dashboard,
    ):
        env = dashboard["env"]
        address = env["WORKDASH_HOST"]
        script = tmp_path / "workdash"
        query_pending = tmp_path / "query-pending"
        release = tmp_path / "release-query"
        script.write_text(
            script.read_text().replace(
                "raise SystemExit(cli.main())",
                "import threading, time\nfrom pathlib import Path\n"
                "from workdash import launcher\n"
                "recover_plugin = launcher.zellij._load_missing_workdash_plugin\n"
                "read_panes = launcher._read_zellij_panes\n"
                "def recover(session, *, stopped):\n"
                "    worker = threading.current_thread()\n"
                "    def read(*args, **kwargs):\n"
                f"        pending, release = Path({str(query_pending)!r}), Path({str(release)!r})\n"
                "        if threading.current_thread() is worker and not pending.exists():\n"
                "            pending.touch()\n"
                "            deadline = time.monotonic() + 60\n"
                "            while not release.exists():\n"
                "                assert time.monotonic() < deadline, 'test did not release query'\n"
                "                time.sleep(0.05)\n"
                "        return read_panes(*args, **kwargs)\n"
                "    launcher._read_zellij_panes = read\n"
                "    recover_plugin(session, stopped=stopped)\n"
                "launcher.zellij._load_missing_workdash_plugin = recover\n"
                "raise SystemExit(cli.main())",
            )
        )
        action = dashboard["action"]
        wait_for = dashboard["wait_for"]
        try:
            pane, _ = dashboard["launch_legacy_dashboard"](with_plugin=False)
            wait_for(query_pending.exists, bool, "plugin recovery did not query Zellij")
            assert not _workdash_plugin_panes(json.loads(action("list-panes", "--json", "--all")))
            record_dir = Path(env["HOME"]) / ".config/workdash/sessions"
            [record] = record_dir.rglob(f"{_session_name_for_address(address)}.json")
            assert json.loads(record.read_text())["dashboard"]["pid"] is not None

            def info():
                return subprocess.run(
                    [script, "info"], env=env, capture_output=True, text=True, timeout=5
                )

            assert info().returncode == 0
            action("write-chars", "--pane-id", pane, "q")
            wait_for(
                info,
                lambda result: (
                    result.returncode == 1 and "No Workdash server is reachable" in result.stderr
                ),
                "quit left the dashboard serving",
            )
            assert json.loads(record.read_text())["dashboard"] == {
                "pid": None,
                "address": address,
            }
            assert "Dashboard exited." not in action("dump-screen", "--pane-id", pane)
        finally:
            release.touch()
        wait_for(
            lambda: action("dump-screen", "--pane-id", pane),
            lambda screen: "Dashboard exited." in screen,
            "dashboard did not finish quitting after the query returned",
        )


@pytest.mark.skipif(sys.platform != "linux", reason="Zellij uses XDG_RUNTIME_DIR on Linux")
def test_implicit_zellij_socket_directories_keep_separate_dashboard_addresses(tmp_path):
    with (
        _private_socket_dir() as sockets,
        _private_socket_dir() as other_sockets,
        dashboard_address_recovery(tmp_path, sockets, implicit_sockets=True) as dashboard,
    ):
        address = dashboard["env"]["WORKDASH_HOST"]
        other_address = address.replace("127.0.0.1", "127.0.0.2")
        dashboard["quit_dashboard"]()
        dashboard["start"](
            XDG_RUNTIME_DIR=other_sockets,
            XDG_CACHE_HOME=f"{other_sockets}/cache",
            WORKDASH_HOST=other_address,
        )
        dashboard["start"]()
        assert dashboard["info"](other_address).returncode == 0


def _dashboard_startup_environment(tmp_path, sockets, *, listens=(), work_repositories=()):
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
    backend = "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})\n"
    if work_repositories:
        backend = (
            "from datetime import UTC, datetime\n"
            "from workdash.control import session\n"
            "from workdash.models import WorkItem, WorkItemKind, WorkItemType\n"
            f"repos = {work_repositories!r}\n"
            "now = datetime.now(UTC)\n"
            "items = [WorkItem(WorkItemKind.ASSIGNED_ISSUE, WorkItemType.ISSUE, repo, 1,\n"
            "                  'Test issue', now, now, f'https://github.com/{repo}/issues/1')\n"
            "         for repo in repos]\n"
            "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: (items, {})\n"
            "session.ensure_worktree = lambda workdir, *args, **kwargs: workdir\n"
        )
    script.write_text(
        f"#!{sys.executable}\n"
        "import workdash.workdash as cli\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        f"{backend}"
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
    from workdash.config import AgentConfig, WorkdashConfig, save_config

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
            repositories=work_repositories or ("owner/repo",),
            listens=listens,
            workdir=str(tmp_path),
            todo_repository="test/todos",
        ),
        Path(env["HOME"]) / ".config/workdash/config.json",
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


def _run_dashboard_terminal(script, env, name, clients, *args):
    """Capture a refusal while keeping an unexpected startup owned by the test."""
    pid, fd = _start_dashboard_terminal(script, env, *args)
    clients.append((name, pid, fd))
    output = bytearray()
    deadline = time.monotonic() + 10
    terminal_closed = False
    while (remaining := deadline - time.monotonic()) > 0:
        if terminal_closed:
            child, status = os.waitpid(pid, os.WNOHANG)
            if child:
                return os.waitstatus_to_exitcode(status), output.decode(errors="replace")
            time.sleep(0.01)
        elif select.select([fd], [], [], remaining)[0]:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                continue
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            output.extend(chunk)
            terminal_closed = not chunk
    pytest.fail(f"Workdash did not exit: {output[-4000:]!r}")


def _vertical_split(tui, assistant):
    return (
        not any(
            p[flag] for p in (tui, assistant) for flag in ("exited", "is_floating", "is_fullscreen")
        )
        and tui["tab_id"] == assistant["tab_id"]
        and tui["pane_x"] == assistant["pane_x"]
        and tui["pane_columns"] == assistant["pane_columns"]
        and tui["pane_y"] + tui["pane_rows"] <= assistant["pane_y"]
    )


def dashboard_restart(
    tmp_path,
    sockets,
    *,
    quit_on_close=False,
    side_by_side=False,
    work_repositories=(),
    implicit_sockets=False,
):
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    script, env = _dashboard_startup_environment(
        tmp_path, sockets, work_repositories=work_repositories
    )
    if implicit_sockets:
        env["XDG_RUNTIME_DIR"] = env.pop("ZELLIJ_SOCKET_DIR")
    if side_by_side:
        script.write_text(
            script.read_text().replace(
                "raise SystemExit(cli.main())",
                "from workdash import launcher\n"
                "startup = launcher._zellij_startup_layout\n"
                "launcher._zellij_startup_layout = lambda *a, **k: startup(*a, **k)"
                ".replace('pane split_direction=\"horizontal\"', 'pane split_direction=\"vertical\"', 1)"
                ".replace('Workdash assistant failed', 'Assistant launch failed')\n"
                "raise SystemExit(cli.main())",
            )
        )
    if quit_on_close:
        Path(env["ZELLIJ_CONFIG_FILE"]).write_text(ZELLIJ_TEST_CONFIG + 'on_force_close "quit"\n')
    address = env["WORKDASH_HOST"]
    name = _session_name_for_address(address)
    clients = []
    cli_output = {}

    def start(*args):
        clients.append(_start_dashboard_terminal(script, env, *args))
        fd = clients[-1][1]
        cli_output[fd] = bytearray()
        return fd

    def run_to_exit(*args):
        owned = []
        try:
            return _run_dashboard_terminal(script, env, name, owned, *args)
        finally:
            clients.extend((pid, fd) for _, pid, fd in owned)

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
        pty_output = {}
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
                        chunk = os.read(fd, 65536)
                        pty_output[fd] = (pty_output.get(fd, b"") + chunk)[-4000:]
                        if fd in cli_output:
                            cli_output[fd].extend(chunk)
                    except OSError as error:
                        if error.errno != errno.EIO:
                            raise
            time.sleep(0.1)
        pytest.fail(f"{name}: {description}; last result: {result!r}; PTY tails: {pty_output!r}")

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

    def launch_dashboard():
        (Path(env["HOME"]) / ".config/zellij").rmdir()
        start()
        dashboard, panes = dashboard_pane("--persistent-pane")
        shell = next(p for p in panes if p["tab_name"] == dashboard["tab_name"] and p != dashboard)
        wait_for(
            lambda: screen(f"terminal_{shell['id']}"),
            lambda text: _SHELL_READY.rstrip() in text,
            "agent pane not ready",
        )
        wait_for(
            lambda: action("list-clients", check=False),
            lambda text: bool(text.splitlines()[1:]),
            "first client did not attach",
        )
        return f"terminal_{dashboard['id']}", f"terminal_{shell['id']}"

    def answer_plugin_prompt(answer):
        try:
            wait_for(
                lambda: action("dump-screen", check=False),
                lambda text: "asks permission" in text and "workdash.wasm" in text,
                "Workdash permission prompt did not open",
            )
        except pytest.fail.Exception as error:
            pytest.fail(f"{error}\n{action('list-clients', check=False)}\n{pane_response()}")
        os.write(clients[-1][1], answer.encode())

    def verify_plugin_prompt_closed():
        wait_for(
            lambda: action("dump-screen", check=False),
            lambda text: "Loaded 0 item(s)." in text and "asks permission" not in text,
            "dashboard not visible after permission approval",
        )
        os.write(clients[0][1], b"/")
        wait_for(
            lambda: action("dump-screen", check=False),
            lambda text: "Filter items by type" in text,
            "dashboard did not receive keyboard input after permission approval",
        )

    def launch_legacy_dashboard(*, with_plugin=True, with_assistant=False):
        from workdash.launcher import _workdash_plugin_path

        plugin = ""
        if with_plugin:
            url = _workdash_plugin_path("test legacy layout").as_uri()
            plugin = f'  floating_panes {{\n    pane {{ plugin location="{url}"; }}\n  }}\n'
        tui = f'pane name="workdash tui" command={json.dumps(str(script))} {{ args "--persistent-pane"; }}\n'
        if with_assistant:
            # Keep the pre-upgrade launch shape and prompt independent of the current launcher.
            prompt = (
                "Help manage Workdash projects as the conversational interface to Workdash. "
                "Use the workdash CLI and workdash-control skill. "
                f"Read the skill at {tmp_path / '.agents/skills/workdash-control/SKILL.md'}. "
                "Introduce yourself in one or two short lines saying you are available and what you do; stay quiet otherwise."
            )
            command = shlex.join([str(tmp_path / "agent"), prompt])
            terminals = (
                'pane split_direction="vertical" {\n'
                f"{tui}"
                f'pane name="workdash agent" cwd={json.dumps(str(tmp_path))} command="/bin/sh" {{\n'
                f'args "-ic" {json.dumps(command)}\n'
                "}\n}\n"
            )
        else:
            terminals = tui + 'pane command="/bin/sh"\n'
        layout = tmp_path / "legacy.kdl"
        layout.write_text(
            f'session_name "{name}"\nlayout {{\n tab name="dashboard" {{\n'
            f"{plugin}{terminals} }}\n}}\n"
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
        if with_plugin:
            answer_plugin_prompt("y")
        return f"terminal_{dashboard['id']}", f"terminal_{shell['id']}"

    def current_panes():
        return {f"terminal_{p['id']}": p for p in terminal_panes(pane_response())}

    def focused_clients():
        return {
            row[0]: row[1]
            for line in action("list-clients").splitlines()[1:]
            if len(row := line.split()) >= 2 and row[0].isdigit()
        }

    def wait_for_split(tui, assistant=None):
        def split(panes):
            if tui not in panes or panes[tui]["tab_name"] != "dashboard":
                return False
            candidates = (
                (pane_id, p)
                for pane_id, p in panes.items()
                if pane_id != tui and p["tab_id"] == panes[tui]["tab_id"] and not p["exited"]
            )
            return any(
                (assistant == pane_id if assistant else p["title"] == "workdash assistant")
                and _vertical_split(panes[tui], p)
                for pane_id, p in candidates
            )

        return wait_for(current_panes, split, "dashboard did not present a vertical split")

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
        wait_for(
            lambda: screen(dashboard),
            lambda text: "(q)uit" in text,
            "original dashboard is not running",
        )

        wait_for_split(dashboard)
        assert current_panes()[shell]["tab_name"] == "user"

    def reopen_dashboard(panes, *, detach_first=False):
        dashboard, shell = panes
        type_in(dashboard, "q")
        wait_for(
            lambda: screen(dashboard),
            lambda text: "Ctrl+Q" in text,
            "dashboard did not quit with session-exit guidance",
        )
        if detach_first:
            detach()
        start("--debug")
        reopened, _ = dashboard_pane("--debug")
        return f"terminal_{reopened['id']}", shell

    def reopen_dashboard_alone_in_tab(panes):
        dashboard, assistant = panes
        tab = current_panes()[dashboard]["tab_id"]
        action("new-tab", "--name", "work")
        type_in(dashboard, "q")
        wait_for(lambda: screen(dashboard), lambda text: "Ctrl+Q" in text, "dashboard did not quit")
        action("close-tab-by-id", str(tab))
        action("detach")
        wait_for(focused_clients, lambda clients: not clients, "last client did not detach")
        start("--debug")
        reopened, _ = dashboard_pane("--debug")
        reopened_id = f"terminal_{reopened['id']}"
        wait_for_split(reopened_id)
        assert assistant not in current_panes()
        filter_items(reopened_id)
        return reopened_id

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
        assert current_panes()[shell]["tab_name"] == "user"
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
        assert _vertical_split(by_id[dashboard], by_id[agent])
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

    def detach():
        os.write(clients[-1][1], b"\x0fd")  # Session mode, then detach.
        wait_for(focused_clients, lambda clients: not clients, "last client did not detach")

    def reattach(panes, *, sole_client=False):
        wait_for(
            lambda: screen(panes[0]),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        if sole_client:
            detach()
        start()
        wait_for(
            lambda: action("list-clients", check=False),
            lambda text: len(text.splitlines()[1:]) == (1 if sole_client else 2),
            "client did not attach",
        )

    def save_and_exit(*saved_names):
        def saved_layout():
            return "\n".join(
                path.read_text() for path in Path(env["XDG_CACHE_HOME"]).rglob("session-layout.kdl")
            )

        action("save-session")
        wait_for(
            saved_layout,
            lambda text: all(json.dumps(name) in text for name in saved_names),
            "Zellij did not serialize the requested panes and tabs",
        )
        stop_session = stopping.enter_context(zellij_resurrection_stops(zellij, env, name, clients))
        stop_session(save=False)
        wait_for(
            lambda: (
                subprocess.run(
                    [zellij, "list-sessions", "--no-formatting"],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=5,
                ).stdout
            ),
            lambda sessions: any(
                line.startswith(f"{name} ") and "(EXITED" in line for line in sessions.splitlines()
            ),
            "Zellij did not save and exit the session",
        )
        # Zellij needs a config directory to resolve the saved layout file on attach.
        (Path(env["HOME"]) / ".config/zellij").mkdir(exist_ok=True)

    def close_first_terminal(panes):
        wait_for(
            lambda: screen(panes[0]),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        pid, _ = clients[0]
        os.kill(pid, signal.SIGHUP)
        wait_for(lambda: os.waitpid(pid, os.WNOHANG)[0], bool, "first client did not exit")

    def verify_dashboard_and_panes_survived(panes):
        from workdash.control.client import WorkdashControlClient

        assert WorkdashControlClient(address).dashboard_session(timeout=2) == name
        assert {f"terminal_{pane['id']}" for pane in terminal_panes(pane_response())} == set(panes)

    stopping = ExitStack()
    try:
        yield {
            "env": env,
            "wait_for": wait_for,
            "start": start,
            "run_to_exit": run_to_exit,
            "save_and_exit": save_and_exit,
            "last_client_pid": lambda: clients[-1][0],
            "detach": detach,
            "cli_output": cli_output,
            "approve_plugin": lambda: answer_plugin_prompt("y"),
            "answer_plugin_prompt": answer_plugin_prompt,
            "press_key": lambda key: os.write(clients[-1][1], key),
            "action": action,
            "verify_plugin_prompt_closed": verify_plugin_prompt_closed,
            "close_first_terminal": close_first_terminal,
            "verify_dashboard_and_panes_survived": verify_dashboard_and_panes_survived,
            "verify_agent_layout": verify_agent_layout,
            "panes": current_panes,
            "clients": focused_clients,
            "type_in": type_in,
            "screen": screen,
            "filter_items": filter_items,
            "wait_for_split": wait_for_split,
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
        try:
            stopping.close()
        finally:
            _cleanup_sessions(zellij, env, [(name, pid, fd) for pid, fd in clients])


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reserved_address_config_follows_native_zellij_precedence(tmp_path):
    zellij = shutil.which("zellij")
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        address = env.pop("WORKDASH_HOST")
        config_dir = tmp_path / "custom-zellij"
        config_dir.mkdir()
        env["ZELLIJ_CONFIG_DIR"] = str(config_dir)
        configs = (
            Path(env["ZELLIJ_CONFIG_FILE"]),
            config_dir / "config.kdl",
            Path(env["HOME"]) / ".config/zellij/config.kdl",
        )
        for config in configs:
            config.write_text(ZELLIJ_TEST_CONFIG + f'env {{ WORKDASH_HOST "{address}"; }}\n')

        name = _session_name_for_address(address)
        clients = []
        try:
            for config, override in zip(configs, ("ZELLIJ_CONFIG_FILE", "ZELLIJ_CONFIG_DIR", None)):
                native = subprocess.run(
                    [zellij, "setup", "--check"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=True,
                )
                assert f'[LOOKING FOR CONFIG FILE FROM]: "{config}"' in native.stdout
                status, output = _run_dashboard_terminal(
                    script, env, name, clients, "--host", address
                )
                assert status == 1, output
                assert f"Remove WORKDASH_HOST from {config}" in output
                if override:
                    env.pop(override)
        finally:
            _cleanup_sessions(zellij, env, clients)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_selected_address_is_inherited_before_the_dashboard_starts(tmp_path):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    zellij = shutil.which("zellij")
    with _private_socket_dir() as sockets:
        script, env = _dashboard_startup_environment(tmp_path, sockets)
        address = env.pop("WORKDASH_HOST")
        name = _session_name_for_address(address)
        other_address = f"127.0.0.2:{address.rsplit(':', 1)[1]}"
        Path(env["ZELLIJ_CONFIG_FILE"]).write_text(
            ZELLIJ_TEST_CONFIG + 'env { WORKDASH_TEST_SENTINEL "from-explicit-file"; }\n'
        )
        release = tmp_path / "release-dashboard"
        script.write_text(
            script.read_text().replace(
                "raise SystemExit(cli.main())",
                "import sys, time\nfrom pathlib import Path\n"
                f"while '--persistent-pane' in sys.argv and not Path({str(release)!r}).exists():\n"
                "    time.sleep(0.05)\nraise SystemExit(cli.main())",
            )
        )
        pid, fd = _start_dashboard_terminal(script, env, "--host", address)
        try:
            agent_host = tmp_path / "agent-host"
            deadline = time.monotonic() + 10
            while not (agent_host.exists() and agent_host.read_text()):
                assert time.monotonic() < deadline, "agent did not start"
                time.sleep(0.05)
            assert agent_host.read_text() == address
            records = Path(env["HOME"]) / ".config/workdash/sessions"
            assert not list(records.rglob(f"{name}.json")), (
                "dashboard registered before opening its gate"
            )

            pane_result = tmp_path / "pane-result"
            subprocess.run(
                [
                    zellij,
                    "--session",
                    name,
                    "action",
                    "new-pane",
                    "--block-until-exit",
                    "--close-on-exit",
                    "--",
                    "/bin/sh",
                    "-c",
                    '{ printf "%s\\n" "$WORKDASH_HOST" "$WORKDASH_TEST_SENTINEL"; '
                    f"WORKDASH_HOST={other_address} workdash; "
                    f'echo "status=$?"; }} > {shlex.quote(str(pane_result))} 2>&1',
                ],
                env=env,
                check=True,
                capture_output=True,
                timeout=5,
            )
            inherited_address, sentinel, *error, status = pane_result.read_text().splitlines()
            assert (inherited_address, sentinel) == (address, "from-explicit-file")
            assert status == "status=1", error
            refusal = "\n".join(error)
            assert address in refusal and other_address in refusal, refusal
            assert not list(records.rglob(f"{name}.json")), "refused launch left a dashboard record"

            release.touch()
            deadline = time.monotonic() + 10
            client = WorkdashControlClient(address)
            while True:
                try:
                    assert client.dashboard_session(timeout=2) == name
                    break
                except WorkdashControlError as error:
                    assert time.monotonic() < deadline, f"first dashboard did not start: {error}"
                    time.sleep(0.05)
        finally:
            _cleanup_sessions(zellij, env, [(name, pid, fd)])


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("attempt", range(2))
def test_reattach_restores_assistant_below_renamed_dashboard(tmp_path, attempt):
    from workdash.prompt_templates import render_prompt

    prompt = render_prompt(
        "conversational_agent.txt",
        skill_path=tmp_path / ".agents/skills/workdash-control/SKILL.md",
    ).strip()
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            tui, assistant = lifecycle["launch_dashboard"]()
            assert lifecycle["panes"]()[assistant]["terminal_command"].startswith(
                "/bin/sh -c # workdash-assistant\n"
            )
            lifecycle["approve_plugin"]()
            action = lifecycle["action"]
            lifecycle["wait_for"](
                lambda: action("dump-screen", "--pane-id", tui),
                lambda text: "Loaded 0 item(s)." in text,
                "dashboard was not ready",
            )
            action("rename-pane", "-p", tui, "my dashboard")
            action("close-pane", "-p", assistant)
            lifecycle["start"]()

            def dashboard_panes():
                return {
                    f"terminal_{p['id']}": p
                    for p in json.loads(action("list-panes", "--all", "--json"))
                    if not p["is_plugin"] and p["tab_name"] == "dashboard"
                }

            panes = lifecycle["wait_for"](
                dashboard_panes, lambda panes: len(panes) == 2, "assistant was not restored"
            )
            assert panes[tui]["title"] == "my dashboard"
            (restored,) = panes.keys() - {tui}
            assert restored != assistant
            assert panes[restored]["title"] == "workdash assistant"
            assert panes[tui]["pane_y"] < panes[restored]["pane_y"]
            assert panes[tui]["pane_columns"] == panes[restored]["pane_columns"]
            assert all(not p["exited"] and not p["is_floating"] for p in panes.values())
            launches = lifecycle["wait_for"](
                lambda: (tmp_path / "agent-launches").read_text().splitlines(),
                lambda lines: len(lines) == 4,
                "configured assistant did not run again",
            )
            assert launches == [str(tmp_path), prompt] * 2
            assert (tmp_path / "agent-host").read_text() == lifecycle["env"]["WORKDASH_HOST"]
            action("rename-pane", "-p", restored, "new conversation")
            action("toggle-fullscreen", "--pane-id", tui)
            lifecycle["start"]()
            repaired = lifecycle["wait_for_split"](tui, restored)
            assert repaired[restored]["title"] == "new conversation"
            assert repaired[restored]["terminal_command"].startswith(
                "/bin/sh -c # workdash-assistant\n"
            )


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("occupied_listener", [False, True], ids=["ready", "bind-failure"])
def test_detach_waits_for_the_dashboard_restart_result(tmp_path, attempt, occupied_listener):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with _private_socket_dir() as sockets, socket.socket() as listener:
        for run in dashboard_restart(tmp_path, sockets):
            host, port = "127.0.0.2", int(run["env"]["WORKDASH_HOST"].split(":")[1])
            if occupied_listener:
                config = Path(run["env"]["HOME"]) / ".config/workdash/config.json"
                settings = json.loads(config.read_text())
                settings["listens"] = [f"{host}@127.0.0.1"]
                config.write_text(json.dumps(settings))
            tui, _ = run["launch_dashboard"]()
            run["approve_plugin"]()
            wait, panes = run["wait_for"], run["panes"]
            wait(
                lambda: run["screen"](tui),
                lambda text: "Loaded 0 item(s)." in text,
                "TUI not loaded",
            )
            run["type_in"](tui, "q")
            wait(lambda: run["screen"](tui), lambda text: "Ctrl+Q" in text, "TUI did not quit")
            run["detach"]()
            original_panes = set(panes())
            loading, release = tmp_path / "loading", tmp_path / "release"
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    "cli.WorkdashBackend.load_items = lambda self, progress_callback=None: ([], {})",
                    "from pathlib import Path\nimport time\n"
                    "def load(self, progress_callback=None):\n"
                    f"    Path({str(loading)!r}).touch()\n"
                    f"    while not Path({str(release)!r}).exists():\n"
                    "        time.sleep(0.05)\n"
                    "    return [], {}\n"
                    "cli.WorkdashBackend.load_items = load",
                )
            )
            if occupied_listener:
                listener.bind((host, port))
                listener.listen()
            fd = run["start"]()
            pid = run["last_client_pid"]()
            try:
                wait(loading.exists, bool, "replacement TUI did not begin loading")
                replacement = next(
                    pid
                    for pid, pane in panes().items()
                    if pid != tui and pane["title"] == "workdash tui"
                )
                run["detach"]()
                # Give the launcher a readiness poll with the TUI still blocked after detach.
                until = time.monotonic() + 1.5
                finished_pid, status = wait(
                    lambda: os.waitpid(pid, os.WNOHANG),
                    lambda result: result[0] != 0 or time.monotonic() >= until,
                    "could not observe the detached launcher",
                )
            finally:
                release.touch()
            if not finished_pid:
                _, status = wait(
                    lambda: os.waitpid(pid, os.WNOHANG),
                    lambda result: result[0] == pid,
                    "launcher did not report the restart result after detach",
                )
            if occupied_listener:
                assert os.waitstatus_to_exitcode(status) != 0
                output = wait(
                    lambda: run["cli_output"][fd],
                    lambda output: (
                        f"Cannot bind Workdash server at {host}:{port}".encode() in output
                    ),
                    "launcher did not report the occupied listener",
                )
                assert os.strerror(errno.EADDRINUSE).encode() in output
                assert not finished_pid
                assert set(panes()) == original_panes
                continue
            assert os.waitstatus_to_exitcode(status) == 0
            assert not finished_pid
            client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])

            def serving_pane():
                try:
                    return client.request("info", {"panes": "none"}, timeout=1)["pane_id"]
                except WorkdashControlError:
                    return None

            pane_id = wait(
                serving_pane, lambda pid: pid is not None, "detached TUI did not finish starting"
            )
            assert f"terminal_{pane_id}" == replacement


def _use_dashboard_pane_environment(patch, run):
    from workdash.control.client import WorkdashControlClient

    info = WorkdashControlClient(run["env"]["WORKDASH_HOST"]).request("info", {"panes": "none"})
    patch.setenv("ZELLIJ_SESSION_NAME", info["session"])
    patch.setenv("ZELLIJ_SESSION_ID", info["session_id"])
    patch.setenv("ZELLIJ_PANE_ID", str(info["pane_id"]))
    for key in ("ZELLIJ_SOCKET_DIR", "XDG_RUNTIME_DIR", "XDG_CACHE_HOME"):
        if key in run["env"]:
            patch.setenv(key, run["env"][key])
        else:
            patch.delenv(key, raising=False)
    return info["session"]


@pytest.mark.parametrize(
    "renamed_to", [None, "dashboard (work)", "group: dashboard", "workdash group: dashboard"]
)
def test_reserved_work_group_uses_a_separate_tab(tmp_path, monkeypatch, renamed_to):
    from workdash.launcher import zellij as zellij_client

    implicit_sockets = renamed_to is None and sys.platform == "linux"
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets, implicit_sockets=implicit_sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            panes = run["panes"]
            dashboard_tab = panes()[tui]["tab_id"]
            if renamed_to:
                run["action"]("rename-tab", "--tab-id", str(dashboard_tab), renamed_to)
            session = _use_dashboard_pane_environment(monkeypatch, run)

            def open_shell(group):
                pane = zellij_client.launch_pane(
                    str(tmp_path),
                    ["/bin/sh"],
                    context="test",
                    work_action="terminal",
                    zellij_session=session,
                    group=group,
                ).pane_id
                run["wait_for"](panes, lambda records: pane in records, "work shell not listed")
                return pane

            action, wait = run["action"], run["wait_for"]
            if renamed_to in {"group: dashboard", "workdash group: dashboard"}:
                before = panes()
                with pytest.raises(RuntimeError, match="rename it before retrying"):
                    open_shell("dashboard")
                assert panes() == before
                continue
            work = open_shell("dashboard")
            work_tab = panes()[work]["tab_id"]
            literal = open_shell("group: dashboard")
            literal_tab = panes()[literal]["tab_id"]
            assert len({work_tab, literal_tab, dashboard_tab}) == 3
            # A legacy tab is left alone when the safe targets already exist.
            retained = open_shell("retained")
            action("rename-tab", "--tab-id", str(panes()[retained]["tab_id"]), "group: dashboard")
            run["type_in"](retained, "draft=preserved; echo DRAFT_READY", enter=True)
            wait(lambda: run["screen"](retained), lambda s: "DRAFT_READY" in s, "shell not ready")
            before = panes()[retained]

            another = open_shell("dashboard")
            another_literal = open_shell("group: dashboard")
            current = panes()
            assert current[another]["tab_id"] == work_tab
            assert current[another_literal]["tab_id"] == literal_tab
            assert current[retained] == before
            assert current[tui]["tab_name"] == (renamed_to or "dashboard")
            assert {pid for pid, p in current.items() if p["tab_id"] == dashboard_tab} == {
                tui,
                assistant,
            }
            prefixed = open_shell("workdash group: dashboard")
            assert panes()[prefixed]["tab_name"] == "workdash group: workdash group: dashboard"
            if renamed_to is None:
                (initial_shell,) = [
                    pid
                    for pid, pane in current.items()
                    if pane["tab_id"] == work_tab and pid not in {work, another}
                ]
                zellij_client.move_live_panes_to_group_tab(
                    session, [work], "workdash group: group: dashboard", context="test"
                )
                assert panes()[work]["tab_id"] == literal_tab
                assert panes()[another]["tab_id"] == work_tab
                action("close-pane", "--pane-id", initial_shell)
                wait(
                    panes, lambda records: initial_shell not in records, "initial shell still open"
                )
                before_close = panes()
                with pytest.raises(RuntimeError, match="ownership is unconfirmed"):
                    open_shell("dashboard")
                assert panes() == before_close
            run["type_in"](retained, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](retained),
                lambda s: "DRAFT:preserved" in s.splitlines(),
                "literal group shell lost its draft",
            )


@pytest.mark.parametrize("group", ["dashboard", "group: dashboard"])
@pytest.mark.parametrize("source", ["legacy literal", "starter closed"])
def test_restored_tab_without_group_ownership_is_a_conflict(tmp_path, monkeypatch, group, source):
    from workdash.control.session import WorkdashControlError
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            session = _use_dashboard_pane_environment(monkeypatch, run)
            alias = f"workdash group: {group}"

            def open_shell(group):
                return zellij_client.launch_pane(
                    str(tmp_path),
                    ["/bin/sh"],
                    context="test",
                    work_action="terminal",
                    zellij_session=session,
                    group=group,
                ).pane_id

            if source == "legacy literal":
                tab = open_shell("legacy")
                action("rename-tab", "--tab-id", str(panes()[tab]["tab_id"]), alias)
            else:
                tab = open_shell(group)
                (starter,) = [
                    pid for pid, p in panes().items() if p["tab_name"] == alias and pid != tab
                ]
                action("close-pane", "--pane-id", starter)
                wait(panes, lambda ps: starter not in ps, "starter did not close")
            title = panes()[tab]["title"]
            run["save_and_exit"](alias, title)
            run["start"]()

            def reopened_session():
                try:
                    return _use_dashboard_pane_environment(monkeypatch, run)
                except WorkdashControlError:
                    return None

            assert wait(reopened_session, bool, "dashboard did not reopen") == session
            restored = wait(
                panes,
                lambda ps: any(p["tab_name"] == alias and p["title"] == title for p in ps.values()),
                "work tab was not restored",
            )
            for requested in (group, alias):
                with pytest.raises(RuntimeError, match="ownership is unconfirmed") as error:
                    open_shell(requested)
                assert alias in str(error.value)
            assert {pid for pid, p in panes().items() if p["tab_name"] == alias} == {
                pid for pid, p in restored.items() if p["tab_name"] == alias
            }
            assert not any(p["tab_name"] == f"workdash group: {alias}" for p in panes().values())


def test_group_reuses_the_project_tab_even_when_the_dashboard_is_in_it(tmp_path, monkeypatch):
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            session = _use_dashboard_pane_environment(monkeypatch, run)
            tab = run["action"]("new-tab", "--name", "project", "--no-focus").strip()
            zellij_client.move_live_panes_to_group_tab(session, [tui], "project", context="test")
            panes = run["panes"]
            assert str(panes()[tui]["tab_id"]) == tab
            pane = zellij_client.launch_pane(
                str(tmp_path),
                ["/bin/sh"],
                context="test",
                work_action="terminal",
                zellij_session=session,
                group="project",
            ).pane_id
            assert str(panes()[pane]["tab_id"]) == tab
            assert {str(p["tab_id"]) for p in panes().values() if p["tab_name"] == "project"} == {
                tab
            }


def test_closed_dashboard_work_tab_is_not_confused_with_a_same_named_replacement(
    tmp_path, monkeypatch
):
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            session = _use_dashboard_pane_environment(monkeypatch, run)
            action, wait, panes = run["action"], run["wait_for"], run["panes"]

            def open_shell(group):
                pane_id = zellij_client.launch_pane(
                    str(tmp_path),
                    ["/bin/sh"],
                    context="test",
                    work_action="terminal",
                    zellij_session=session,
                    group=group,
                ).pane_id
                return wait(panes, lambda records: pane_id in records, "work shell not listed")[
                    pane_id
                ]["tab_id"]

            original_tab = open_shell("dashboard")
            original_panes = {pid for pid, p in panes().items() if p["tab_id"] == original_tab}
            action("close-tab-by-id", str(original_tab))
            wait(panes, lambda records: original_panes.isdisjoint(records), "work tab still open")
            literal_tab = open_shell("group: dashboard")
            assert literal_tab != panes()[tui]["tab_id"]
            assert open_shell("group: dashboard") == literal_tab
            replacement = open_shell("dashboard")
            assert replacement not in {literal_tab, panes()[tui]["tab_id"]}
            assert open_shell("dashboard") == replacement
            assert open_shell("group: dashboard") == literal_tab


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("missing_tab", [False, True], ids=["existing-tab", "missing-tab"])
def test_restart_does_not_take_the_original_clients_project_focus(
    tmp_path, monkeypatch, attempt, missing_tab
):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            project_tab = action("new-tab", "--name", "project").strip()
            (project,) = [p for p, data in panes().items() if str(data["tab_id"]) == project_tab]
            partner = action(
                "new-pane", "--tab-id", project_tab, "--no-focus", "--direction", "right"
            ).strip()
            if missing_tab:
                with monkeypatch.context() as patch:
                    session = _use_dashboard_pane_environment(patch, run)
                    work = zellij_client.launch_pane(
                        str(tmp_path),
                        ["/bin/sh"],
                        context="test",
                        work_action="terminal",
                        zellij_session=session,
                        group="dashboard",
                    ).pane_id
                item_tab = panes()[work]["tab_id"]
                assert panes()[work]["tab_name"] == "workdash group: dashboard"
            else:
                item_tab = int(action("new-tab", "--name", "item", "--no-focus").strip())
            geometry = ("tab_id", "tab_name", "pane_x", "pane_y", "pane_columns", "pane_rows")
            before = {
                pid: tuple(p[key] for key in geometry)
                for pid, p in panes().items()
                if pid in {project, partner} or p["tab_id"] == item_tab
            }
            run["type_in"](project, "draft=preserved; echo PROJECT_READY", enter=True)
            wait(
                lambda: run["screen"](project),
                lambda s: "PROJECT_READY" in s.splitlines(),
                "project not ready",
            )
            (original,) = run["clients"]()
            run["type_in"](tui, "q")
            wait(lambda: run["screen"](tui), lambda s: "Ctrl+Q" in s, "dashboard did not quit")
            exited = set()
            if missing_tab:
                action("close-tab-by-id", str(panes()[tui]["tab_id"]))
                assert all(p["tab_name"] != "dashboard" for p in panes().values())
            else:
                tab = str(panes()[tui]["tab_id"])
                for title in ("workdash tui", "workdash assistant"):
                    exited.add(
                        action(
                            "new-pane",
                            "--tab-id",
                            tab,
                            "--no-focus",
                            "--name",
                            title,
                            "--",
                            "/bin/false",
                        ).strip()
                    )
                wait(
                    panes,
                    lambda ps: all(pid in ps and ps[pid]["exited"] for pid in exited),
                    "exited panes were not held",
                )
            assert run["clients"]() == {original: project}
            returning_fd = run["start"]("--debug")
            client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])

            def serving_pane():
                try:
                    info = client.request("info", {"panes": "none"}, timeout=1)
                except WorkdashControlError:
                    return None
                return f"terminal_{info['pane_id']}"

            reopened = wait(serving_pane, bool, "dashboard did not restart")
            assert reopened != tui
            if missing_tab:
                current = run["wait_for_split"](reopened)
                assert current[reopened]["tab_id"] != item_tab
            else:
                wait(
                    lambda: run["cli_output"][returning_fd],
                    lambda out: b"Dashboard cleanup deferred" in out,
                    "cleanup deferral was not reported",
                )
                current = panes()
                assert current[tui]["tab_name"] == "dashboard"
                assert all(current[pid]["exited"] for pid in exited)
            if missing_tab and assistant in current:
                pytest.fail("closed assistant was unexpectedly reused")
            assert {pid: tuple(current[pid][key] for key in geometry) for pid in before} == before
            assert run["clients"]()[original] == project
            (returning,) = run["clients"]().keys() - {original}
            position = current[reopened]["tab_position"] + 1
            os.write(returning_fd, b"\x14" + str(position).encode())  # Tab mode, then tab number.
            dashboard_ids = {pid for pid, p in current.items() if p["tab_name"] == "dashboard"}
            wait(
                run["clients"],
                lambda clients: clients.get(returning) in dashboard_ids,
                "returning terminal did not reach dashboard",
            )
            run["type_in"](project, 'printf "PROJECT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](project),
                lambda s: "PROJECT:preserved" in s.splitlines(),
                "project shell lost its draft",
            )
            assert run["clients"]()[original] == project


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("restart", [False, True], ids=["attach", "restart"])
def test_dashboard_does_not_target_a_separate_work_group(tmp_path, attempt, restart):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            action("rename-tab", "--tab-id", str(panes()[tui]["tab_id"]), "daily triage")
            group_tab = action("new-tab", "--name", "dashboard").strip()
            action(
                "new-pane",
                "--tab-id",
                group_tab,
                "--",
                "/bin/sh",
                "-c",
                "# workdash-group-pane\nexec /bin/sh -i",
            )
            if restart:
                run["type_in"](tui, "q")
                wait(
                    lambda: run["screen"](tui),
                    lambda text: "Ctrl+Q" in text,
                    "dashboard did not quit",
                )
            fields = ("tab_id", "tab_name", "pane_x", "pane_y", "pane_rows", "pane_columns")

            def geometry(inventory):
                return {pid: tuple(p[key] for key in fields) for pid, p in inventory.items()}

            before = geometry(panes())
            run["detach"]()
            fd = run["start"]()
            warning = b"the `dashboard` tab contains a Workdash work group"
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda state: warning in state[1] or geometry(state[0]) != before,
                "dashboard collision was not reported",
            )
            assert geometry(panes()) == before
            assert (b"Error:" if restart else b"Warning:") in run["cli_output"][fd]
            assert warning in run["cli_output"][fd]
            if not restart:
                position = panes()[tui]["tab_position"] + 1
                os.write(fd, b"\x14" + str(position).encode())
                wait(
                    run["clients"],
                    lambda clients: list(clients.values()) == [tui],
                    "returning terminal did not focus the original dashboard",
                )
                assert "Filter items by type" not in run["screen"](tui)
                os.write(fd, b"/")
                wait(
                    lambda: run["screen"](tui),
                    lambda text: "Filter items by type" in text,
                    "original dashboard did not receive returning terminal input",
                )
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("renamed", [False, True], ids=["named", "renamed"])
def test_restart_does_not_resize_tiled_work_in_the_dashboard(tmp_path, attempt, renamed):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            action(
                "new-pane",
                "--tab-id",
                str(panes()[tui]["tab_id"]),
                "--",
                "/bin/sh",
                "-c",
                "# workdash-group-pane\nexec /bin/sh -i",
            )
            if renamed:
                action("rename-tab", "--tab-id", str(panes()[tui]["tab_id"]), "daily triage")
            run["type_in"](tui, "q")
            wait(
                lambda: run["screen"](tui), lambda text: "Ctrl+Q" in text, "dashboard did not quit"
            )
            fields = ("tab_id", "tab_name", "pane_x", "pane_y", "pane_rows", "pane_columns")

            def geometry(inventory):
                return {pid: tuple(p[key] for key in fields) for pid, p in inventory.items()}

            before = geometry(panes())
            run["detach"]()
            fd = run["start"]()
            warning = b"contains protected tiled work"
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda state: warning in state[1] or geometry(state[0]) != before,
                "dashboard restart did not report protected tiled work",
            )
            assert geometry(panes()) == before
            assert b"Error:" in run["cli_output"][fd] and warning in run["cli_output"][fd]
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("profile_source", ["explicit", "xdg"])
def test_dashboard_auth_overrides_do_not_change_inherited_shell_auth(
    tmp_path, attempt, profile_source
):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            env = run["env"]
            env["GH_TOKEN"] = "session-token"
            env.pop("GH_CONFIG_DIR", None)
            env.pop("XDG_CONFIG_HOME", None)
            baseline = Path(env["HOME"]) / ".config/gh"
            xdg = tmp_path / "selected profiles"
            profile = (
                tmp_path / "explicit gh profile" if profile_source == "explicit" else xdg / "gh"
            )
            auth_log = tmp_path / "auth-status"
            selected = tmp_path / "selected tools"
            selected.mkdir()
            for directory, token, config in (
                (tmp_path, "session-token", baseline),
                (selected, "command-token", profile),
            ):
                gh = directory / "gh"
                gh.write_text(
                    '#!/bin/sh\ntest "$*" = "auth status" || exit 1\n'
                    "profile=${GH_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/gh}\n"
                    f'printf "%s:%s:%s:%s:%s\\n" "$ZELLIJ_PANE_ID" "$GH_TOKEN" "$0" "$profile" "${{XDG_CONFIG_HOME-}}" >> {shlex.quote(str(auth_log))}\n'
                    f'test "$GH_TOKEN" = {token} && test "$profile" = {shlex.quote(str(config))}\n'
                )
                gh.chmod(0o755)
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    "cli.GitHubClient.check_authentication = lambda self: None\n", ""
                )
            )
            tui, _ = run["launch_dashboard"]()
            run["approve_plugin"]()
            wait, screen = run["wait_for"], run["screen"]
            wait(
                lambda: screen(tui), lambda text: "Loaded 0 item(s)." in text, "dashboard not ready"
            )
            run["type_in"](tui, "q")
            wait(
                lambda: screen(tui),
                lambda text: _SHELL_READY.rstrip() in text,
                "session shell not ready",
            )
            command = (
                f"XDG_CONFIG_HOME={shlex.quote(str(xdg))} "
                f"PATH={shlex.quote(str(selected))}:$PATH GH_TOKEN=command-token workdash"
            )
            if profile_source == "explicit":
                command = f"GH_CONFIG_DIR={shlex.quote(str(profile))} {command}"
            run["type_in"](tui, command, enter=True)
            client = WorkdashControlClient(env["WORKDASH_HOST"])

            def serving_pane():
                try:
                    return client.request("info", {"panes": "none"}, timeout=1)["pane_id"]
                except WorkdashControlError:
                    return None

            pane_id = wait(
                serving_pane,
                lambda pid: pid is not None and f"terminal_{pid}" != tui,
                "dashboard did not reopen with the command token",
            )
            reopened = f"terminal_{pane_id}"
            assert (
                f"{pane_id}:command-token:{selected / 'gh'}:{profile}:"
                in auth_log.read_text().splitlines()
            )
            run["type_in"](reopened, "q")
            wait(
                lambda: screen(reopened),
                lambda text: _SHELL_READY.rstrip() in text,
                "replacement shell not ready",
            )
            # Clear any pending terminal input left by the TUI before probing the shell.
            run["action"]("send-keys", "--pane-id", reopened, "Ctrl u")
            run["type_in"](reopened, 'gh auth status; printf "AUTH:%s\\n" "$?"', enter=True)
            wait(
                lambda: screen(reopened),
                lambda text: "AUTH:0" in text.splitlines(),
                "shell authentication failed",
            )
            assert (
                auth_log.read_text().splitlines()[-1]
                == f"{pane_id}:session-token:{tmp_path / 'gh'}:{baseline}:"
            )


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("layout", ["legacy", "missing-plugin", "assistant-move"])
def test_restart_restores_the_original_assistant_after_rename(tmp_path, attempt, layout):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            if layout == "legacy":
                tui, assistant = run["launch_legacy_dashboard"](with_assistant=True)
            else:
                tui, assistant = run["launch_dashboard"]()
                run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes = run["action"], run["panes"]
            original = panes()[tui]["tab_id"]
            action("rename-pane", "-p", assistant, "conversation")
            action("rename-tab", "--tab-id", str(original), "daily triage")
            if layout != "legacy":
                [plugin] = _workdash_plugin_panes(
                    json.loads(action("list-panes", "--json", "--all"))
                )
                action("close-pane", "-p", f"plugin_{plugin['id']}")
                assert not _workdash_plugin_panes(
                    json.loads(action("list-panes", "--json", "--all"))
                )
            # An existing dashboard destination requires moving the assistant rather than renaming.
            destination = (
                int(
                    action(
                        "new-tab",
                        "--no-focus",
                        "--layout-string",
                        'layout { tab name="dashboard" { pane name="workdash tui" command="/bin/false"; }; }',
                    )
                )
                if layout == "assistant-move"
                else original
            )

            run["type_in"](tui, "q")
            run["wait_for"](
                lambda: run["screen"](tui), lambda text: "Ctrl+Q" in text, "dashboard did not quit"
            )
            run["detach"]()
            run["start"]()
            client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])

            def serving_pane():
                try:
                    info = client.request("info", {"panes": "none"}, timeout=1)
                    return f"terminal_{info['pane_id']}"
                except WorkdashControlError:
                    return None

            reopened = run["wait_for"](
                serving_pane, lambda pid: pid and pid != tui, "TUI did not reopen"
            )
            restored = run["wait_for_split"](reopened, assistant)
            assert restored[reopened]["tab_id"] == destination
            assert restored[assistant]["title"] == "conversation"
            assert "work-in-progress" in run["screen"](assistant)
            assert (tmp_path / "agent-launches").read_text().splitlines().count(str(tmp_path)) == 1


@pytest.mark.parametrize("attempt", range(2))
def test_restart_reuses_renamed_dashboard_with_a_shell(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            original = panes()[tui]["tab_id"]
            draft = action("new-pane", "--tab-id", str(original), "--no-focus").strip()
            run["type_in"](draft, "draft=preserved; echo SHELL_READY", enter=True)
            wait(
                lambda: run["screen"](draft),
                lambda text: "SHELL_READY" in text.splitlines(),
                "draft shell not ready",
            )
            action("rename-tab", "--tab-id", str(original), "daily triage")
            project_tab = int(action("new-tab", "--name", "project"))
            (project,) = [p for p, pane in panes().items() if pane["tab_id"] == project_tab]
            geometry = ("tab_id", "pane_x", "pane_y", "pane_rows", "pane_columns")
            before = tuple(panes()[project][key] for key in geometry)

            reopened, _ = run["reopen_dashboard"]((tui, assistant), detach_first=True)
            restored = run["wait_for_split"](reopened, assistant)
            assert reopened != tui and restored[reopened]["tab_id"] == original
            assert restored[tui]["tab_name"] == restored[draft]["tab_name"] == "user"
            assert tuple(restored[project][key] for key in geometry) == before
            assert "work-in-progress" in run["screen"](assistant)
            run["type_in"](draft, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](draft),
                lambda text: "DRAFT:preserved" in text.splitlines(),
                "shell lost its draft",
            )


@pytest.mark.parametrize("attempt", range(2))
def test_repeated_restarts_reuse_the_user_tab(tmp_path, attempt):
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])

            def serving_pane():
                try:
                    info = client.request("info", {"panes": "none"}, timeout=1)
                    return f"terminal_{info['pane_id']}"
                except WorkdashControlError:
                    return None

            parked = []
            for _ in range(3):
                parked.append(tui)
                run["reopen_dashboard"]((tui, assistant), detach_first=True)
                tui = run["wait_for"](
                    serving_pane,
                    lambda pid: pid is not None and pid not in parked,
                    "dashboard did not reopen",
                )
                run["wait_for"](
                    run["panes"],
                    lambda ps: all(
                        ps.get(pid, {}).get("tab_name") == "user" and not ps[pid]["exited"]
                        for pid in parked
                    ),
                    "previous dashboard shells did not move to user",
                )
                current = run["wait_for_split"](tui, assistant)
                assert len({current[pid]["tab_id"] for pid in parked}) == 1
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize(
    "arrangement", ["side-by-side", "floating", "fullscreen", "inverted", "legacy-side-by-side"]
)
def test_reattach_repairs_split_without_restarting_panes(tmp_path, attempt, arrangement):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets, side_by_side=arrangement == "side-by-side"):
            if arrangement == "legacy-side-by-side":
                tui, assistant = run["launch_legacy_dashboard"](with_assistant=True)
            else:
                tui, assistant = run["launch_dashboard"]()
                run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes = run["action"], run["panes"]
            legacy_shell = None
            if arrangement == "side-by-side":
                assert "Assistant launch failed" in panes()[assistant]["terminal_command"]
            if arrangement == "legacy-side-by-side":
                pane = panes()[assistant]
                commands = " ".join(
                    str(pane.get(field)) for field in ("pane_command", "terminal_command")
                )
                assert (
                    "Help manage Workdash projects as the conversational interface to Workdash."
                    in commands
                )
                assert "[workdash-dashboard-assistant]" not in commands
                legacy_shell = action(
                    "new-pane",
                    "--tab-id",
                    str(pane["tab_id"]),
                    "--no-focus",
                    "--",
                    "/bin/sh",
                    "-c",
                    "exec /bin/sh -i",
                    "shell",
                    "/bin/sh -c # workdash-assistant\nnot a wrapper",
                ).strip()
                assert "# workdash-assistant\n" in panes()[legacy_shell]["terminal_command"]
            action("rename-pane", "-p", assistant, "conversation")
            if arrangement == "floating":
                action("toggle-pane-embed-or-floating", "--pane-id", tui)
            elif arrangement == "fullscreen":
                action("toggle-fullscreen", "--pane-id", tui)
            elif arrangement == "inverted":
                action("move-pane", "down", "--pane-id", tui)
            assert not _vertical_split(panes()[tui], panes()[assistant])
            expected = {tui, assistant} if legacy_shell is None else {tui, assistant, legacy_shell}
            assert set(panes()) == expected
            if legacy_shell is None:
                run["start"]()
            else:
                run["reattach"]((tui, assistant), sole_client=True)
            current = run["wait_for_split"](tui, assistant)
            assert len(run["clients"]()) == (2 if legacy_shell is None else 1)
            if legacy_shell is None:
                assert current.keys() == expected
            else:
                assert expected <= current.keys()
                assert (
                    current[legacy_shell]["tab_name"] == "user"
                    and not current[legacy_shell]["exited"]
                )
            assert current[assistant]["title"] == "conversation"
            assert "work-in-progress" in run["screen"](assistant)
            assert (tmp_path / "agent-launches").read_text().splitlines().count(str(tmp_path)) == 1


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_repairs_same_tab_without_plugin_installation(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    f"cli.launcher.__file__ = {str(tmp_path / 'no-plugin' / 'launcher.py')!r}\n"
                    "raise SystemExit(cli.main())",
                )
            )
            tui, assistant = run["launch_legacy_dashboard"](with_plugin=False, with_assistant=True)
            panes = run["panes"]()
            assert not _vertical_split(panes[tui], panes[assistant])

            run["start"]()
            assert run["wait_for_split"](tui, assistant).keys() == {tui, assistant}


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_returns_live_panes_to_dashboard_tab(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            action("rename-pane", "-p", tui, "my dashboard")
            action("rename-tab-by-id", str(panes()[tui]["tab_id"]), "old dashboard")
            destination = int(action("new-tab", "--name", "dashboard").strip())
            (shell,) = [pid for pid, pane in panes().items() if pane["tab_id"] == destination]
            run["type_in"](shell, "draft=preserved; echo SHELL_READY", enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "SHELL_READY" in text.splitlines(),
                "destination shell did not accept input",
            )
            work = int(action("new-tab", "--name", "work").strip())
            (work_shell,) = [pid for pid, pane in panes().items() if pane["tab_id"] == work]
            wait(
                run["clients"],
                lambda clients: work_shell in clients.values(),
                "work tab did not get focus",
            )

            run["reattach"]((tui, assistant), sole_client=True)
            restored = run["wait_for_split"](tui, assistant)
            assert restored[tui]["tab_id"] == destination
            assert restored[tui]["title"] == "my dashboard"
            assert restored[shell]["tab_name"] == "user"
            run["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "DRAFT:preserved" in text.splitlines(),
                "destination shell lost its draft",
            )


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("stale_assistant", [False, True], ids=["live", "exited"])
def test_reattach_cleans_up_later_shell_after_renaming_dashboard(
    tmp_path, attempt, stale_assistant
):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            if stale_assistant:
                agent = tmp_path / "agent"
                agent.write_text(
                    agent.read_text().replace(
                        "for line in sys.stdin:\n",
                        "for line in sys.stdin:\n    if line.strip().endswith('exit-for-test'):\n        break\n",
                    )
                )
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            original_tab = panes()[tui]["tab_id"]
            action("rename-tab", "--tab-id", str(original_tab), "old dashboard")
            if stale_assistant:
                run["type_in"](assistant, "exit-for-test", enter=True)
                wait(panes, lambda ps: ps[assistant]["exited"], "assistant did not exit")
            action("new-tab", "--name", "work")
            run["reattach"]((tui, assistant), sole_client=True)
            expected = None if stale_assistant else assistant
            restored = run["wait_for_split"](tui, expected)
            if stale_assistant:
                assert assistant not in restored
            shell = action(
                "new-pane", "--tab-id", str(restored[tui]["tab_id"]), "--no-focus"
            ).strip()
            run["type_in"](shell, "draft=preserved; echo SHELL_READY", enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "SHELL_READY" in text.splitlines(),
                "shell not ready",
            )

            run["detach"]()
            fd = run["start"]()
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda result: (
                    result[0][shell]["tab_name"] == "user"
                    or b"Zellij tab ID differs from its position" in result[1]
                ),
                "second attach did not repair the dashboard",
            )
            assert panes()[shell]["tab_name"] == "user"
            assert run["wait_for_split"](tui, expected)[tui]["tab_id"] == original_tab
            run["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "DRAFT:preserved" in text.splitlines(),
                "shell lost its draft",
            )


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_renames_the_dashboard_pair_without_a_plugin(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes = run["action"], run["panes"]
            original = panes()[tui]["tab_id"]
            [plugin] = _workdash_plugin_panes(json.loads(action("list-panes", "--json", "--all")))
            action("close-pane", "-p", f"plugin_{plugin['id']}")
            action("rename-tab", "--tab-id", str(original), "daily triage")

            run["reattach"]((tui, assistant), sole_client=True)
            restored = run["wait_for_split"](tui, assistant)
            assert restored[tui]["tab_id"] == original
            assert restored.keys() == {tui, assistant}
            assert not _workdash_plugin_panes(json.loads(action("list-panes", "--json", "--all")))
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("assistant_closed", [False, True], ids=["live", "closed"])
def test_reattach_restores_renamed_original_with_a_shell(tmp_path, attempt, assistant_closed):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            original = panes()[tui]["tab_id"]
            shell = action("new-pane", "--tab-id", str(original), "--no-focus").strip()
            run["type_in"](shell, "draft=preserved; echo SHELL_READY", enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "SHELL_READY" in text.splitlines(),
                "shell not ready",
            )
            action("rename-tab", "--tab-id", str(original), "daily triage")
            if assistant_closed:
                action("close-pane", "--pane-id", assistant)

            run["reattach"]((tui, assistant), sole_client=True)
            restored = run["wait_for_split"](tui, None if assistant_closed else assistant)
            assert restored[tui]["tab_id"] == original
            assert restored[shell]["tab_name"] == "user" and not restored[shell]["exited"]
            if not assistant_closed:
                assert "work-in-progress" in run["screen"](assistant)
            run["type_in"](shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](shell),
                lambda text: "DRAFT:preserved" in text.splitlines(),
                "shell lost its draft",
            )


@pytest.mark.parametrize("move_assistant", [False, True], ids=["tui-only", "both-roles"])
def test_reattach_preserves_project_layout_when_dashboard_panes_are_moved_there(
    tmp_path, monkeypatch, move_assistant
):
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes = run["action"], run["panes"]
            old_tab = str(panes()[tui]["tab_id"])
            action("rename-tab", "--tab-id", old_tab, "old dashboard")
            if move_assistant:
                # Keep the source tab open so moving both panes does not shift tab positions.
                action("new-pane", "--tab-id", old_tab, "--no-focus")
            project = int(action("new-tab", "--name", "project").strip())
            (shell,) = [pid for pid, pane in panes().items() if pane["tab_id"] == project]
            held = None
            project_panes = [shell]
            if move_assistant:
                partner = action(
                    "new-pane", "--tab-id", str(project), "--direction", "right"
                ).strip()
                held = action(
                    "new-pane",
                    "--tab-id",
                    str(project),
                    "--name",
                    "workdash assistant",
                    "--",
                    "/bin/sh",
                    "-c",
                    "echo PROJECT_RESULT",
                ).strip()
                run["wait_for"](
                    panes, lambda ps: ps.get(held, {}).get("exited"), "project output not held"
                )
                project_panes.extend([partner, held])
            geometry = ("tab_id", "tab_name", "pane_x", "pane_y", "pane_columns", "pane_rows")
            before = {pid: tuple(panes()[pid][key] for key in geometry) for pid in project_panes}
            with monkeypatch.context() as patch:
                for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
                    patch.setenv(key, run["env"][key])
                zellij_client.move_live_panes_to_group_tab(
                    _session_name_for_address(run["env"]["WORKDASH_HOST"]),
                    [tui, assistant] if move_assistant else [tui],
                    "project",
                    context="move TUI for test",
                )
            assert panes()[assistant]["tab_name"] == (
                "project" if move_assistant else "old dashboard"
            )
            assert panes()[tui]["tab_id"] == project
            action("focus-pane-id", shell, check=False)
            run["wait_for"](
                run["clients"], lambda clients: shell in clients.values(), "project not focused"
            )

            run["reattach"]((tui, assistant), sole_client=True)
            restored = run["wait_for_split"](tui, assistant)
            assert restored[tui]["tab_id"] != project
            assert {pid: tuple(restored[pid][key] for key in geometry) for pid in before} == before
            if held is not None:
                assert "PROJECT_RESULT" in run["screen"](held)


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_does_not_move_a_tiled_tui_out_of_protected_work(tmp_path, monkeypatch, attempt):
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            with monkeypatch.context() as patch:
                for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
                    patch.setenv(key, run["env"][key])
                session = _session_name_for_address(run["env"]["WORKDASH_HOST"])
                work = zellij_client.launch_pane(
                    str(tmp_path),
                    ["/bin/sh"],
                    context="test",
                    work_action="terminal",
                    zellij_session=session,
                    group="project",
                ).pane_id
                zellij_client.move_live_panes_to_group_tab(
                    session, [tui], "project", context="test"
                )
            if panes()[tui]["is_floating"]:
                action("toggle-pane-embed-or-floating", "--pane-id", tui)
            before = wait(
                panes,
                lambda ps: ps[tui]["tab_id"] == ps[work]["tab_id"] and not ps[tui]["is_floating"],
                "TUI did not tile beside the work pane",
            )
            run["detach"]()
            fd = run["start"]()
            current = wait(
                panes,
                lambda ps: (
                    ps[tui]["tab_name"] != "project"
                    or b"moving the dashboard TUI would resize protected work"
                    in run["cli_output"][fd]
                ),
                "reattach did not consider moving the TUI",
            )
            geometry = ("tab_id", "pane_x", "pane_y", "pane_rows", "pane_columns")
            assert all(current[work][key] == before[work][key] for key in geometry)
            assert current[tui]["tab_id"] == before[tui]["tab_id"]
            assert "(q)uit" in run["screen"](tui)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("case", ["unique", "ambiguous", "renamed"])
def test_reattach_recognizes_a_relocated_legacy_assistant(tmp_path, attempt, case):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_legacy_dashboard"](with_assistant=True)
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            action("focus-pane-id", assistant, check=False)
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [assistant],
                "assistant not focused",
            )
            run["press_key"](b"\x14b")
            displaced = wait(
                panes,
                lambda ps: ps[assistant]["tab_id"] != ps[tui]["tab_id"],
                "assistant did not move",
            )
            original = displaced[assistant]["tab_id"]
            other = None
            if case == "renamed":
                action("rename-pane", "-p", assistant, "planning")
            else:
                other = action(
                    "new-pane",
                    "--tab-id",
                    str(original),
                    "--no-focus",
                    "--name",
                    "workdash agent" if case == "ambiguous" else "separate conversation",
                    "--",
                    *displaced[assistant]["terminal_command"].split(maxsplit=2),
                ).strip()
                wait(
                    lambda: run["screen"](other),
                    lambda text: _SHELL_READY.rstrip() in text,
                    "second legacy command did not start",
                )
                assert (
                    panes()[other]["terminal_command"] == displaced[assistant]["terminal_command"]
                )

            run["detach"]()
            fd = run["start"]()
            current = wait(
                panes,
                lambda ps: (
                    ps[assistant]["tab_id"] == ps[tui]["tab_id"]
                    or any(p["title"] == "workdash assistant" for p in ps.values())
                    or b"could not identify the legacy assistant safely" in run["cli_output"][fd]
                ),
                "reattach did not consider the legacy assistant",
            )
            assert not any(p["title"] == "workdash assistant" for p in current.values())
            if case == "unique":
                current = run["wait_for_split"](tui, assistant)
                assert current[other]["title"] == "separate conversation"
            else:
                assert b"could not identify the legacy assistant safely" in run["cli_output"][fd]
                assert current[assistant]["tab_id"] == original
                assert "(q)uit" in run["screen"](tui)
            if other is not None:
                assert current[other]["tab_id"] == original
                assert not current[other]["exited"]
            else:
                assert current[assistant]["title"] == "planning"
                assert (tmp_path / "agent-launches").read_text().splitlines().count(
                    str(tmp_path)
                ) == 1
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_leaves_a_legacy_assistant_beside_the_tui_in_a_project(
    tmp_path, monkeypatch, attempt
):
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_legacy_dashboard"](with_assistant=True)
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            action("new-pane", "--tab-id", str(panes()[tui]["tab_id"]), "--no-focus")
            project = int(action("new-tab", "--name", "project").strip())
            with monkeypatch.context() as patch:
                for key in ("ZELLIJ_SOCKET_DIR", "XDG_CACHE_HOME"):
                    patch.setenv(key, run["env"][key])
                zellij_client.move_live_panes_to_group_tab(
                    _session_name_for_address(run["env"]["WORKDASH_HOST"]),
                    [tui, assistant],
                    "project",
                    context="move legacy dashboard panes for test",
                )
            before = panes()
            assert before[tui]["tab_id"] == before[assistant]["tab_id"] == project

            run["detach"]()
            fd = run["start"]()
            warning = (
                b"Warning: Failed to restore dashboard layout: "
                b"could not identify the assistant outside the dashboard tab"
            )
            current = wait(
                panes,
                lambda ps: warning in run["cli_output"][fd] or ps[tui]["tab_id"] != project,
                "reattach did not consider the legacy assistant in the project tab",
            )
            assert warning in run["cli_output"][fd]
            assert current.keys() == before.keys()
            placement = ("tab_id", "tab_name", "pane_x", "pane_y", "pane_columns", "pane_rows")
            assert all(
                current[pid][key] == pane[key] for pid, pane in before.items() for key in placement
            )
            assert "work-in-progress" in run["screen"](assistant)


@pytest.mark.parametrize("attempt", range(2))
def test_second_attach_keeps_the_failed_assistant_open(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            (tmp_path / "agent").write_text(
                f"#!/bin/sh\nprintf '%s\\n' {shlex.quote(_SHELL_READY)}\n"
                "read -r _\nprintf '%s\\n' 'Could not load agent settings'\nexit 23\n"
            )
            tui, failed = run["launch_dashboard"]()
            run["approve_plugin"]()
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            run["type_in"](failed, "fail", enter=True)
            wait(panes, lambda ps: ps[failed]["exited"], "failed assistant did not stay open")
            action("focus-pane-id", failed)
            (original,) = wait(
                run["clients"],
                lambda clients: list(clients.values()) == [failed],
                "the original terminal did not focus the failed assistant",
            )

            fd = run["start"]()
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda state: (
                    failed not in state[0] or b"cannot restore the dashboard assistant" in state[1]
                ),
                "the returning terminal did not consider the failed assistant",
            )
            assert panes()[failed]["exited"]
            assert run["clients"]()[original] == failed
            assert b"close exited dashboard panes" in run["cli_output"][fd]
            assert "Could not load agent settings" in run["screen"](failed)
            assert "Workdash assistant failed (exit 23)" in run["screen"](failed)
            assert "(q)uit" in run["screen"](tui)


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_does_not_move_another_clients_focused_shell(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            tab = str(panes()[tui]["tab_id"])
            other = action("new-pane", "--tab-id", tab, "--no-focus").strip()
            draft = action("new-pane", "--tab-id", tab).strip()
            (original,) = run["clients"]()
            action("focus-pane-id", draft, check=False)
            wait(
                run["clients"],
                lambda clients: clients.get(original) == draft,
                "draft shell not focused",
            )
            run["press_key"](b"draft=preserved; echo FOCUSED_READY\r")
            wait(
                lambda: run["screen"](draft),
                lambda text: "FOCUSED_READY" in text.splitlines(),
                "the original client could not type in the draft shell",
            )
            fd = run["start"]()
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda result: (
                    b"Dashboard cleanup deferred" in result[1]
                    or result[0][other]["tab_name"] != "dashboard"
                ),
                "cleanup deferral was not reported",
            )
            assert panes()[other]["tab_name"] == panes()[draft]["tab_name"] == "dashboard"
            assert run["clients"]()[original] == draft

            run["type_in"](draft, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
            wait(
                lambda: run["screen"](draft),
                lambda text: "DRAFT:preserved" in text.splitlines(),
                "draft shell lost its input",
            )

            run["close_first_terminal"]((tui, assistant))
            wait(
                run["clients"],
                lambda clients: len(clients) == 1,
                "original terminal did not detach",
            )
            run["reattach"]((tui, assistant), sole_client=True)
            restored = run["wait_for_split"](tui, assistant)
            assert restored[other]["tab_name"] == restored[draft]["tab_name"] == "user"


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize(
    ("case", "item_view"),
    [
        ("work-group", None),
        ("dashboard-group", "current"),
        ("dashboard-group", "legacy"),
    ],
    ids=["work-group", "dashboard-group-current", "dashboard-group-legacy"],
)
def test_sole_reattach_cleans_dashboard_only_when_safe(
    tmp_path, monkeypatch, attempt, case, item_view
):
    from workdash import launcher
    from workdash.launcher import zellij as zellij_client

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            if case == "work-group":
                draft = action(
                    "new-pane", "--tab-id", str(panes()[tui]["tab_id"]), "--no-focus"
                ).strip()
            with monkeypatch.context() as patch:
                session = _use_dashboard_pane_environment(patch, run)
                group = "dashboard" if case == "dashboard-group" else "user"
                work = [
                    zellij_client.launch_pane(
                        str(tmp_path),
                        ["/bin/sh"],
                        context="test",
                        work_action="terminal",
                        zellij_session=session,
                        group=group,
                    ).pane_id
                    for _ in range(2)
                ]
                if case == "dashboard-group":
                    draft = zellij_client.open_viewer(
                        session,
                        [
                            "/bin/sh",
                            "-c",
                            "echo VIEWER_READY; read -r line",
                            "workdash-view",
                            "workdash-group-pane",
                            "workdash-view",
                            "argument",
                        ],
                        executable="/bin/sh",
                    )
                    wait(
                        lambda: run["screen"](draft),
                        lambda text: "VIEWER_READY" in text.splitlines(),
                        "standalone viewer did not start",
                    )
                    assert panes()[draft]["tab_name"] == "dashboard"
                    document = tmp_path / "item.md"
                    document.write_text("# Protected item document\n")
                    executable = str(tmp_path / "workdash")
                    if item_view == "current":
                        before_view = panes()
                        launcher.open_markdown(
                            str(document),
                            shlex.join([executable, "view"]),
                            format="markdown",
                            needs_pane=True,
                            zellij_session=session,
                        )
                        (item,) = panes().keys() - before_view.keys()
                        assert panes()[item]["terminal_command"].startswith(
                            "/bin/sh -c # workdash-view\n"
                        )
                    else:
                        # Released item viewers ran inside the generic pane wrapper.
                        item = launcher._launch_zellij_pane(
                            [
                                "/bin/sh",
                                "-c",
                                '"$@" || { printf "\\nPress Enter to close this pane.\\n"; read -r _; }',
                                "workdash-view",
                                executable,
                                "view",
                                document.as_uri(),
                            ],
                            zellij_session=session,
                            floating=True,
                            checked_executable=executable,
                        )
                    wait(
                        lambda: run["screen"](item),
                        lambda text: "Protected item document" in text,
                        "item viewer did not render",
                    )
            protected = [*work, item] if case == "dashboard-group" else work
            before = {pid: panes()[pid] for pid in protected}
            if case == "dashboard-group":
                assert before[item]["is_floating"]
            project = int(action("new-tab", "--name", "project"))
            (project_pane,) = [pid for pid, p in panes().items() if p["tab_id"] == project]
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [project_pane],
                "project pane did not receive focus before detach",
            )
            run["detach"]()
            fd = run["start"]()
            if case == "dashboard-group":
                wait(
                    lambda: run["cli_output"][fd],
                    lambda out: b"Workdash work group" in out,
                    "collision not reported",
                )
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [tui],
                "returning client did not focus the dashboard after repair",
            )
            current = panes()
            assert current[draft]["tab_name"] == "user"
            if case == "work-group":
                assert {current[p]["tab_name"] for p in work} == {"workdash group: user"}
            if case == "dashboard-group":
                assert current[item]["tab_name"] == "dashboard"
                assert "Protected item document" in run["screen"](item)
            assert all(
                current[pid][key] == before[pid][key]
                for pid in protected
                for key in (
                    "tab_id",
                    "pane_x",
                    "pane_y",
                    "pane_rows",
                    "pane_columns",
                    "is_floating",
                )
            )


@pytest.mark.parametrize("attempt", range(2))
def test_stale_cleanup_keeps_protected_work_geometry(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            tab = str(panes()[tui]["tab_id"])
            group = action(
                "new-pane",
                "--tab-id",
                tab,
                "--",
                "/bin/sh",
                "-c",
                "# workdash-group-pane\nexec /bin/sh -i",
            ).strip()
            action("focus-pane-id", group)
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [group],
                "group not focused",
            )
            tiled = action(
                "new-pane",
                "--tab-id",
                tab,
                "--direction",
                "down",
                "--name",
                "workdash assistant",
                "--",
                "/bin/false",
            ).strip()
            floating = action(
                "new-pane",
                "--tab-id",
                tab,
                "--floating",
                "--name",
                "workdash tui",
                "--",
                "/bin/false",
            ).strip()
            current = wait(
                panes,
                lambda ps: all(ps.get(pid, {}).get("exited") is True for pid in (tiled, floating)),
                "stale commands did not finish",
            )
            fields = ("tab_id", "pane_x", "pane_y", "pane_rows", "pane_columns", "is_floating")
            before = tuple(current[group][field] for field in fields)
            assert not current[tiled]["is_floating"] and current[floating]["is_floating"]

            run["reattach"]((tui, assistant), sole_client=True)
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [tui],
                "dashboard not focused after cleanup",
            )
            current = panes()
            assert tuple(current[group][field] for field in fields) == before
            assert current[tiled]["exited"] and floating not in current


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("permission", ["cached", "prompt"])
def test_sole_reattach_resumes_cleanup_after_plugin_recovery(tmp_path, attempt, permission):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            action, panes, wait = run["action"], run["panes"], run["wait_for"]

            def plugins():
                return _workdash_plugin_panes(json.loads(action("list-panes", "--json", "--all")))

            run["answer_plugin_prompt"]("y" if permission == "cached" else "n")
            if permission == "prompt":
                wait(plugins, lambda found: not found, "initial plugin did not close after denial")
            run["verify_dashboard_and_agent"]((tui, assistant))
            dashboard_tab = str(panes()[tui]["tab_id"])
            draft = action("new-pane", "--tab-id", dashboard_tab, "--no-focus").strip()
            action("new-tab", "--name", "project")
            run["type_in"](tui, "q")
            wait(lambda: run["screen"](tui), lambda text: "Ctrl+Q" in text, "TUI did not quit")
            for plugin in plugins():
                action("close-pane", "-p", f"plugin_{plugin['id']}")
            tui = action(
                "new-pane",
                "--tab-id",
                dashboard_tab,
                "--no-focus",
                "--name",
                "workdash tui",
                "--",
                str(tmp_path / "workdash"),
                "--persistent-pane",
            ).strip()
            wait(
                lambda: run["screen"](tui),
                lambda text: "Loaded 0 item(s)." in text,
                "replacement TUI not ready",
            )
            assert not plugins()
            run["detach"]()
            fd = run["start"]()
            if permission == "prompt":
                current = wait(
                    panes,
                    lambda ps: (
                        any(p["tab_name"] == "user" for p in ps.values())
                        or b"Dashboard cleanup skipped" in run["cli_output"][fd]
                    ),
                    "cleanup did not reach the move while permission was pending",
                )
                assert any(p["tab_name"] == "user" for p in current.values())
                assert current[draft]["tab_name"] == "dashboard"
                [plugin] = plugins()
                action("focus-pane-id", f"plugin_{plugin['id']}", check=False)
                run["answer_plugin_prompt"]("y")
            assert (
                wait(
                    panes,
                    lambda ps: ps[draft]["tab_name"] == "user",
                    "cleanup did not resume after plugin recovery",
                )[tui]["tab_name"]
                == "dashboard"
            )
            run["wait_for_split"](tui, assistant)


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("group", ["dashboard", "user"])
def test_reattach_preserves_legacy_work_group(tmp_path, attempt, group):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            dashboard = str(panes()[tui]["tab_id"])
            tab = dashboard if group == "dashboard" else action("new-tab", "--name", group).strip()
            marker = tmp_path / "workdash-pane-legacy" / "launch" / "pane-0"
            marker.parent.mkdir(parents=True)
            # Older grouped launches used the generic pane wrapper.
            work = action(
                "new-pane",
                "--tab-id",
                tab,
                "--no-focus",
                "--",
                "/bin/sh",
                "-c",
                'claim="$ZELLIJ_PANE_ID"; cmd=$2; [ -f "$cmd" ] && [ -x "$cmd" ] || claim=missing; '
                '[ -n "$ZELLIJ_PANE_ID" ] && command -p ln -s "$claim" "$1" 2>/dev/null '
                '&& [ "$claim" != missing ] || exit 1; shift 2; exec "$@"',
                "workdash-pane",
                str(marker),
                "/bin/sh",
                "/bin/sh",
                "-i",
            ).strip()
            wait(marker.is_symlink, bool, "legacy work pane did not start")
            shell = action(
                "new-pane",
                "--tab-id",
                dashboard,
                "--no-focus",
                *(["--floating"] if group == "dashboard" else []),
            ).strip()
            before = panes()[work]
            project_tab = int(action("new-tab", "--name", "project"))
            (project,) = [pid for pid, p in panes().items() if p["tab_id"] == project_tab]
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [project],
                "project not focused",
            )

            run["reattach"]((tui, assistant), sole_client=True)
            wait(
                run["clients"],
                lambda clients: list(clients.values()) == [tui],
                "dashboard repair did not finish",
            )
            current = panes()
            assert current[shell]["tab_name"] == ("user" if group == "dashboard" else "dashboard")
            assert all(
                current[work][key] == before[key]
                for key in ("tab_id", "tab_name", "pane_x", "pane_y", "pane_rows", "pane_columns")
            )
            assert not current[work]["exited"]


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_reuses_workdash_user_tab_after_saved_session_exit(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            tab = str(panes()[tui]["tab_id"])
            original = action(
                "new-pane", "--tab-id", tab, "--name", "original spare", "--no-focus"
            ).strip()
            run["reattach"]((tui, assistant), sole_client=True)
            current = wait(
                panes, lambda ps: ps[original]["tab_name"] == "user", "first spare was not moved"
            )
            (starter,) = [
                p for p, data in current.items() if data["tab_name"] == "user" and p != original
            ]
            wait(
                lambda: run["screen"](starter),
                lambda s: _SHELL_READY.rstrip() in s,
                "cleanup starter not ready",
            )
            run["type_in"](starter, "sleep 197", enter=True)
            action("new-pane", "--tab-id", tab, "--name", "another spare", "--no-focus")
            run["save_and_exit"]("user", "original spare", "another spare", "197")
            run["start"]()
            current = wait(
                panes,
                lambda ps: any(
                    p["title"] == "another spare" and p["tab_name"] == "user" for p in ps.values()
                ),
                "restored cleanup tab was not reused",
            )
            user_tabs = {p["tab_id"] for p in current.values() if p["tab_name"] == "user"}
            assert len(user_tabs) == 1
            assert {"original spare", "another spare"} <= {
                p["title"] for p in current.values() if p["tab_id"] in user_tabs and not p["exited"]
            }
            (starter,) = [
                p for p in current.values() if "sleep 197" in (p["terminal_command"] or "")
            ]
            assert starter["tab_id"] in user_tabs and starter["is_held"]


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_repairs_split_without_moving_a_deferred_floating_draft(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            tab = str(panes()[tui]["tab_id"])
            closed = action("new-tab", "--name", "to-close").strip()
            spare = action("new-pane", "--tab-id", tab, "--no-focus").strip()
            run["reattach"]((tui, assistant), sole_client=True)
            wait(panes, lambda ps: ps[spare]["tab_name"] == "user", "user tab was not created")
            draft = action("new-pane", "--tab-id", tab, "--floating", "--no-focus").strip()
            action("toggle-pane-embed-or-floating", "--pane-id", assistant)
            action("close-tab-by-id", closed)
            before = panes()[draft]
            assert before["is_floating"] and panes()[assistant]["is_floating"]

            run["detach"]()
            fd = run["start"]()
            wait(
                lambda: run["cli_output"][fd],
                lambda out: b"Zellij tab ID differs from its position" in out,
                "expected move refusal was not reported",
            )
            current = run["wait_for_split"](tui, assistant)
            assert current[draft]["is_floating"]
            assert all(
                current[draft][key] == before[key]
                for key in (
                    "tab_id",
                    "pane_x",
                    "pane_y",
                    "pane_rows",
                    "pane_columns",
                )
            )


@pytest.mark.parametrize("attempt", range(2))
@pytest.mark.parametrize("change", ["second_client", "closed_owner"])
def test_reattach_rechecks_cleanup_before_dispatching_the_move(tmp_path, attempt, change):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, panes, wait = run["action"], run["panes"], run["wait_for"]
            draft = action(
                "new-pane", "--tab-id", str(panes()[tui]["tab_id"]), "--no-focus"
            ).strip()
            reached, release = tmp_path / "move-ready", tmp_path / "release"
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    "import time\nfrom pathlib import Path\nfrom workdash.launcher import Zellij\n"
                    "original = Zellij._move_panes_with_workdash_plugin\n"
                    "def move(self, *args, **kwargs):\n"
                    f"    Path({str(reached)!r}).touch()\n"
                    f"    while not Path({str(release)!r}).exists():\n"
                    "        time.sleep(0.05)\n"
                    "    return original(self, *args, **kwargs)\n"
                    "Zellij._move_panes_with_workdash_plugin = move\nraise SystemExit(cli.main())",
                )
            )
            run["detach"]()
            fd = run["start"]()
            try:
                wait(reached.exists, bool, "repair did not reach the move boundary")
                if change == "closed_owner":
                    [(owner, tab)] = [
                        (pid, p) for pid, p in panes().items() if p["tab_name"] == "user"
                    ]
                    keeper = action(
                        "new-pane", "--tab-id", str(tab["tab_id"]), "--no-focus"
                    ).strip()
                    action("close-pane", "-p", owner)
                    wait(panes, lambda ps: owner not in ps, "ownership marker was not closed")
                    warning = b"ownership is unconfirmed"
                else:
                    (first,) = run["clients"]()
                    run["start"]()
                    attached = wait(
                        run["clients"],
                        lambda clients: len(clients) == 2,
                        "second terminal not attached",
                    )
                    (second,) = attached.keys() - {first}
                    run["press_key"](b"\x141")
                    run["press_key"](b" ")
                    action("focus-pane-id", draft, check=False)
                    wait(
                        run["clients"],
                        lambda clients: clients.get(second) == draft,
                        "draft not focused",
                    )
                    warning = b"Dashboard cleanup deferred"
            finally:
                release.touch()
            current = wait(
                panes,
                lambda ps: warning in run["cli_output"][fd] or ps[draft]["tab_name"] == "user",
                "pane was neither moved nor reported as deferred",
            )
            assert current[draft]["tab_name"] == "dashboard"
            if change == "closed_owner":
                assert current[keeper]["tab_id"] == tab["tab_id"]
            else:
                assert run["clients"]()[second] == draft


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_moves_held_output_and_restores_assistant_despite_shell_title(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            tab = str(panes()[tui]["tab_id"])
            action("close-pane", "-p", assistant)
            project = action("new-tab", "--name", "project", "--no-focus").strip()
            lookalike = action(
                "new-pane",
                "--tab-id",
                project,
                "--no-focus",
                "--name",
                "workdash agent",
                "--",
                "/bin/sh",
                "-ic",
                "sleep 300 # 'Help manage Workdash projects as the conversational interface to Workdash. Use the workdash CLI and workdash-control skill.'",
            ).strip()
            title_matches = [
                action(
                    "new-pane",
                    "--tab-id",
                    tab,
                    "--no-focus",
                    "--name",
                    "workdash assistant",
                    *command,
                ).strip()
                for command in ([], ["--", "sleep", "300"])
            ]
            held = action(
                "new-pane",
                "--tab-id",
                tab,
                "--no-focus",
                "--name",
                "results",
                "--",
                "/bin/sh",
                "-c",
                "echo PRESERVED_RESULT",
            ).strip()
            stale = {
                action(
                    "new-pane", "--tab-id", tab, "--no-focus", "--name", title, "--", "/bin/false"
                ).strip()
                for title in ("workdash tui", "workdash assistant")
            }
            wait(
                panes,
                lambda ps: all(ps.get(pid, {}).get("exited") is True for pid in stale | {held}),
                "commands did not finish",
            )

            run["reattach"]((tui, assistant), sole_client=True)
            current = wait(
                panes,
                lambda ps: all(
                    ps.get(pid, {}).get("tab_name") == "user" for pid in [*title_matches, held]
                ),
                "ordinary panes were not moved",
            )
            assert stale.isdisjoint(current)
            assert all(not current[pid]["exited"] for pid in title_matches)
            assert current[held]["exited"]
            assert "PRESERVED_RESULT" in run["screen"](held)
            restored = run["wait_for_split"](tui)
            assert restored[lookalike]["tab_name"] == "project"
            assert not restored[lookalike]["exited"]
            wait(
                lambda: (tmp_path / "agent-launches").read_text().splitlines().count(str(tmp_path)),
                lambda count: count == 2,
                "the configured assistant did not run again",
            )


@pytest.mark.parametrize("attempt", range(2))
def test_reattach_defers_moving_an_assistant_another_client_is_using(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            (original,) = run["clients"]()
            action("focus-pane-id", assistant, check=False)
            wait(
                run["clients"],
                lambda clients: clients.get(original) == assistant,
                "assistant not focused",
            )
            run["press_key"](b"\x14b")  # Break the focused pane into a new tab.
            relocated = wait(
                panes, lambda ps: ps[assistant]["tab_name"] != "dashboard", "assistant did not move"
            )
            action("go-to-tab-by-id", str(relocated[assistant]["tab_id"]))
            action("focus-pane-id", assistant, check=False)
            wait(
                run["clients"],
                lambda clients: clients.get(original) == assistant,
                "relocated assistant not focused",
            )

            fd = run["start"]()
            wait(
                lambda: (panes(), run["cli_output"][fd]),
                lambda result: (
                    b"Dashboard cleanup deferred" in result[1]
                    or result[0][assistant]["tab_name"] == "dashboard"
                ),
                "reattach did not consider the relocated assistant",
            )
            assert panes()[assistant]["tab_id"] == relocated[assistant]["tab_id"]
            assert run["clients"]()[original] == assistant


@pytest.mark.parametrize("attempt", range(2))
def test_inside_reattach_does_not_redirect_the_other_client(tmp_path, attempt):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["verify_dashboard_and_agent"]((tui, assistant))
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            work = int(action("new-tab", "--name", "work").strip())
            project = int(action("new-tab", "--name", "project", "--no-focus").strip())
            (invoking,) = [pid for pid, pane in panes().items() if pane["tab_id"] == work]
            (other,) = [pid for pid, pane in panes().items() if pane["tab_id"] == project]
            (original,) = run["clients"]()
            fd = run["start"]()
            attached = wait(
                run["clients"], lambda clients: len(clients) == 2, "second client not attached"
            )
            (second,) = attached.keys() - {original}
            release = tmp_path / "invoke"
            run["type_in"](
                invoking,
                f"while [ ! -f {shlex.quote(str(release))} ]; do sleep 0.1; done; workdash; echo REPAIR_DONE",
                enter=True,
            )
            os.write(fd, b"\x14" + str(panes()[other]["tab_position"] + 1).encode())
            wait(
                run["clients"],
                lambda clients: clients.get(second) == other,
                "second client's shell not focused",
            )
            os.write(fd, b"echo OTHER_READY\r")
            wait(
                lambda: run["screen"](other),
                lambda text: "OTHER_READY" in text.splitlines(),
                "second client did not type",
            )
            release.touch()
            wait(
                lambda: run["screen"](invoking),
                lambda text: "REPAIR_DONE" in text.splitlines(),
                "in-session reattach did not return",
            )
            assert run["clients"]() == {original: invoking, second: other}


@pytest.mark.parametrize("failure", ["missing-config", "diverged-user-tab"])
def test_attach_keeps_the_verified_dashboard_available_if_repair_fails(tmp_path, failure):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, assistant = run["launch_dashboard"]()
            run["approve_plugin"]()
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            wait(
                lambda: run["screen"](tui),
                lambda s: "Loaded 0 item(s)." in s,
                "dashboard not ready",
            )
            if failure == "missing-config":
                action("close-pane", "-p", assistant)
                (Path(run["env"]["HOME"]) / ".config/workdash/config.json").unlink()
                expected = b"cannot restore the dashboard assistant"
            else:
                tab = str(panes()[tui]["tab_id"])
                closed = action("new-tab", "--name", "to-close").strip()
                spare = action("new-pane", "--tab-id", tab, "--no-focus").strip()
                run["reattach"]((tui, assistant), sole_client=True)
                current = wait(
                    panes, lambda ps: ps[spare]["tab_name"] == "user", "user tab was not created"
                )
                user = current[spare]["tab_id"]
                run["wait_for_split"](tui, assistant)
                action("close-pane", "-p", assistant)
                draft = action("new-pane", "--tab-id", tab, "--name", "draft").strip()
                run["type_in"](draft, "draft=preserved; echo DRAFT_READY", enter=True)
                wait(
                    lambda: run["screen"](draft),
                    lambda s: "DRAFT_READY" in s.splitlines(),
                    "draft shell not ready",
                )
                action("close-tab-by-id", closed)
                assert any(
                    p["tab_id"] == user and p["tab_position"] != user for p in panes().values()
                )
                run["detach"]()
                expected = b"cannot restore the dashboard assistant"
            before = {pid: p["tab_id"] for pid, p in panes().items()}
            fd = run["start"]()
            wait(
                lambda: run["cli_output"][fd],
                lambda out: expected in out and b"Warning:" in out,
                "repair failure did not produce a warning",
            )
            assert len(run["clients"]()) == (2 if failure == "missing-config" else 1)
            assert {pid: p["tab_id"] for pid, p in panes().items()} == before
            assert "(q)uit" in run["screen"](tui)
            if failure == "diverged-user-tab":
                assert b"Zellij tab ID differs from its position" in run["cli_output"][fd]
                run["type_in"](draft, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
                wait(
                    lambda: run["screen"](draft),
                    lambda s: "DRAFT:preserved" in s.splitlines(),
                    "repair lost the draft",
                )


def test_restart_keeps_the_returning_client_attached_if_focus_fails(tmp_path):
    from workdash.control.client import WorkdashControlClient

    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, _ = run["launch_dashboard"]()
            run["approve_plugin"]()
            wait, screen = run["wait_for"], run["screen"]
            wait(lambda: screen(tui), lambda s: "Loaded 0 item(s)." in s, "dashboard not ready")
            run["type_in"](tui, "q")
            wait(lambda: screen(tui), lambda s: "Ctrl+Q" in s, "dashboard did not quit")
            run["detach"]()

            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    "import os, subprocess\n"
                    "from workdash.control.client import probe_dashboard_session\n"
                    "run = subprocess.run\n"
                    "def fail_focus(command, *args, **kwargs):\n"
                    "    if command[3:5] == ['action', 'go-to-tab-by-id']:\n"
                    "        assert probe_dashboard_session(os.environ['WORKDASH_HOST'])\n"
                    "        raise PermissionError('Zellij focus command denied')\n"
                    "    return run(command, *args, **kwargs)\n"
                    "subprocess.run = fail_focus\n"
                    "raise SystemExit(cli.main())",
                )
            )
            fd = run["start"]()
            pid = run["last_client_pid"]()
            output = wait(
                lambda: run["cli_output"][fd],
                lambda out: b"Zellij focus command denied" in out,
                "post-restart focus failure was not reported",
            )
            assert b"Warning: Zellij focus command denied" in output
            client = WorkdashControlClient(run["env"]["WORKDASH_HOST"])
            pane_id = client.request("info", {"panes": "none"}, timeout=1)["pane_id"]
            replacement = f"terminal_{pane_id}"
            assert replacement != tui
            assert replacement in run["panes"]()
            assert len(run["clients"]()) == 1
            assert os.waitpid(pid, os.WNOHANG) == (0, 0)

            run["detach"]()
            _, status = wait(
                lambda: os.waitpid(pid, os.WNOHANG),
                lambda result: result[0] == pid,
                "returning launcher did not exit after detach",
            )
            assert os.waitstatus_to_exitcode(status) == 0


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_to_new_session_preserves_agent_without_relaunching(tmp_path):
    with _shared_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            panes = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"](panes)
            lifecycle["reattach"](panes)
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
    from workdash import dashboard_record
    from workdash.control.client import WorkdashControlClient
    from workdash.control.session import WorkdashControlError
    from workdash.dashboard_record import DashboardRecord, DashboardRecords
    from workdash.launcher import zellij as zellij_client

    # Patch the launcher's default to avoid the real server on port 8765.
    address = _free_dashboard_address()
    name = _session_name_for_address(address)
    port = int(name.removeprefix("workdash-"))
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
        "launcher.Zellij._attach_dashboard = lambda *args, restart, **kwargs: restart()\n"
        "launcher.os.execvp = lambda *args: sys.exit(0)\n"
        "cli.GitHubClient.check_authentication = lambda self: None\n"
        "cli.WorkdashCommands.preload_config = lambda self: WorkdashConfig()\n"
        + (f"control.SERVER_PORT = {port}\n" if selected == "unset" else "")
        + "raise SystemExit(cli.main(['--debug']))\n"
    )
    home = _temporary_home(tmp_path)
    monkeypatch.setenv("HOME", home)
    monkeypatch.delenv("WORKDASH_HOST", raising=False)
    monkeypatch.setattr(dashboard_record, "SESSIONS_DIR", Path(home) / ".config/workdash/sessions")
    with DashboardRecords().dashboard_registration(
        DashboardRecord(name, os.getpid(), address), previous=None
    ):
        pass
    with live_zellij_session(monkeypatch, name=name):
        env = os.environ.copy()
        if selected == "custom":
            env["WORKDASH_HOST"] = address
        subprocess.run([sys.executable, str(wrapper)], env=env, check=True, timeout=15)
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
        subprocess.run(
            [shutil.which("zellij"), "--session", name, "action", "go-to-tab-name", "dashboard"],
            env=env,
            check=True,
            timeout=5,
        )
        deadline = time.monotonic() + 10
        while len(_workdash_plugin_panes(zellij_client.load_zellij_panes(name))) != 1:
            assert time.monotonic() < deadline, "restart did not load the Workdash plugin"
            time.sleep(0.1)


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
    name = f"workdash-{port}"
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
        _approve_workdash_plugin(action)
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
def running_dashboard_return(tmp_path, *, last_detach=False):
    with _private_socket_dir() as sockets:
        for run in dashboard_restart(tmp_path, sockets):
            tui, _ = run["launch_dashboard"]()
            run["approve_plugin"]()
            run["wait_for"](
                lambda: run["screen"](tui),
                lambda s: "Loaded 0 item(s)." in s,
                "dashboard not ready",
            )
            action, wait, panes = run["action"], run["wait_for"], run["panes"]
            tab = int(action("new-tab", "--name", "work").strip())
            (work,) = [pid for pid, p in panes().items() if p["tab_id"] == tab]
            (original,) = run["clients"]()
            run["type_in"](work, 'draft="work-in-progress"; echo WORK_READY', enter=True)
            wait(
                lambda: run["screen"](work),
                lambda s: "WORK_READY" in s.splitlines(),
                "shell not ready",
            )
            if last_detach:
                run["press_key"](b"\x0fd")
                wait(run["clients"], lambda current: not current, "first client did not detach")
            fd = returning = None

            def attach():
                nonlocal fd, returning
                fd = run["start"]("--refresh")
                existing = set() if last_detach else {original}
                attached = wait(
                    run["clients"], lambda c: c.keys() - existing, "returning client did not attach"
                )
                (returning,) = attached.keys() - existing
                return wait(
                    lambda: run["cli_output"][fd],
                    lambda out: b"new options are ignored" in out,
                    "attach did not acknowledge ignored options",
                )

            def press_filter():
                if not last_detach:
                    position = panes()[tui]["tab_position"] + 1
                    os.write(fd, b"\x14" + str(position).encode())
                wait(
                    run["clients"],
                    lambda clients: clients.get(returning) == tui,
                    "returning client did not focus TUI",
                )
                os.write(fd, b"/")

            def verify_original_dashboard():
                wait(
                    lambda: run["screen"](tui),
                    lambda s: "Filter items by type" in s,
                    "original dashboard did not receive input",
                )
                assert [pid for pid, p in panes().items() if p["title"] == "workdash tui"] == [tui]
                if not last_detach:
                    assert run["clients"]()[original] == work

            def verify_shell_draft():
                run["type_in"](work, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
                wait(
                    lambda: run["screen"](work),
                    lambda s: "DRAFT:work-in-progress" in s.splitlines(),
                    "shell lost its draft",
                )

            yield {
                "attach": attach,
                "press_filter": press_filter,
                "verify_original_dashboard": verify_original_dashboard,
                "verify_shell_draft": verify_shell_draft,
            }


@pytest.mark.parametrize("attempt", range(2))
def test_attach_after_last_client_detaches_from_other_tab(tmp_path, attempt):
    with running_dashboard_return(tmp_path, last_detach=True) as dashboard:
        dashboard["attach"]()
        dashboard["press_filter"]()
        dashboard["verify_original_dashboard"]()
        dashboard["verify_shell_draft"]()


@pytest.mark.private_zellij_server
def test_move_live_plugin_pane_preserves_identity(tmp_path, monkeypatch):
    from workdash.launcher import _zellij_startup_layout
    from workdash.launcher import zellij as zellij_client

    layout = _zellij_startup_layout(
        ["/bin/sh", "-i"],
        session_name="workdash-layout",
        agent_command=["sleep", "120"],
        workdir=str(tmp_path),
    )
    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None, layout=layout) as (name, _),
    ):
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
        _select_workdash_plugin_prompt(action)
        action("write-chars", "y")
        thread.join(timeout=20)
        assert not thread.is_alive()
        assert "error" not in outcome
        assert outcome["result"]["pane_ids"] == [pane_id]
        panes = zellij_client.load_zellij_panes(name)
        target = next(p for p in panes if p.get("is_plugin") and p.get("id") == targets[0]["id"])
        assert target["title"] == "move-target"
        assert target["tab_name"] == "project"
        _assert_workdash_plugin_hidden(zellij_client, name)
