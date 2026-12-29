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
import termios
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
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
        "from workdash.repo_worktree import PreparedWorktree\n"
        f"control.ensure_worktree = lambda *_args, **_kwargs: {str(tmp_path)!r}\n"
        f"control.prepare_worktree = lambda *_args, **kw: PreparedWorktree(Path({str(tmp_path)!r}), kw['git'])\n"
        "control.get_merge_base = lambda *_args, **_kwargs: None\n"
        f"app.SERVER_LOG_PATH = Path({str(tmp_path / 'workdash.log')!r})\n"
        "from workdash.github_client import GitHubClient\n"
        "GitHubClient.linked_authored_open_pull_request_context = lambda *_args, **_kwargs: None\n"
        "GitHubClient.fetch_launch_context = lambda *_args, **_kwargs: {}\n"
        "GitHubClient.default_branch = lambda *_args, **_kwargs: 'main'\n"
        "control.build_launch_agent_prompt = lambda *_args, **_kwargs: 'test prompt'\n"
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
def private_live_zellij_session(monkeypatch, *, config=None, width=120):
    """A uniquely-named session on a private per-test Zellij server."""
    with _private_zellij_env(monkeypatch) as session_env:
        with _start_live_zellij_session(session_env, config, width=width) as (name, _):
            yield name


@pytest.mark.private_zellij_server
def test_group_tab_reuses_empty_tab_in_detached_session(monkeypatch):
    from workdash.launcher import zellij as client

    with (
        _private_zellij_env(monkeypatch) as session_env,
        _start_live_zellij_session(session_env, None) as (name, fd),
    ):
        zellij = shutil.which("zellij")
        assert zellij is not None

        def action(*args):
            return subprocess.run(
                [zellij, "--session", name, "action", *args],
                capture_output=True,
                text=True,
                check=True,
                timeout=15,
            ).stdout

        os.write(fd, b" ")
        action("detach")
        deadline = time.monotonic() + 5
        while action("list-clients").splitlines()[1:]:
            assert time.monotonic() < deadline, "last client did not detach"
            time.sleep(0.1)

        tab_id = client._group_tab_id(zellij, name, "project", context="test")
        assert client._group_tab_id(zellij, name, "project", context="test") == tab_id
        tabs = json.loads(action("list-tabs", "--json"))
        assert [str(tab["tab_id"]) for tab in tabs if tab["name"] == "project"] == [tab_id]
        assert not any(str(pane.get("tab_id")) == tab_id for pane in client.load_zellij_panes(name))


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
    from workdash.launcher import find_zellij_pane, launch_terminal_context
    from workdash.launcher import zellij as zellij_client

    for repo in ("first", "second", "third"):
        (tmp_path / repo).mkdir()

    with live_zellij_session(monkeypatch) as name:
        starting = threading.Barrier(2, timeout=5)

        def code(repo, group):
            if group:
                starting.wait()
            return executor.launch(
                str(tmp_path / repo),
                "hello",
                ["/bin/sh", "-c", "sleep 120"],
                zellij_session=name,
                group=group,
            )

        def terminal():
            starting.wait()
            return launch_terminal_context(
                str(tmp_path / "second"), zellij_session=name, group=tab_name
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            agent = pool.submit(code, "first", tab_name)
            shell = pool.submit(terminal)
            grouped = (agent.result(10), shell.result(10))
        ungrouped = code("third", None)
        panes = zellij_client.load_zellij_panes(name)
        for launch in grouped:
            pane = find_zellij_pane(panes, launch.pane_id)
            assert pane is not None and pane["tab_name"] == tab_name
        assert len({p["tab_id"] for p in panes if p.get("tab_name") == tab_name}) == 1
        pane = find_zellij_pane(panes, ungrouped.pane_id)
        assert pane is not None and pane["tab_name"] != tab_name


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
        reopened, _, _ = lifecycle["reopen_dashboard"](panes)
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
def test_move_live_panes_to_group_tab_after_tab_closure(tmp_path, monkeypatch):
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
        pid_file = tmp_path / "pid"
        launch = zellij_client.launch_pane(
            str(tmp_path),
            [
                "/bin/sh",
                "-c",
                f"echo $$ > {pid_file}; echo preserved-content; "
                f"while [ ! -e {stop} ]; do sleep 0.1; done",
            ],
            context="test",
            work_action="terminal",
            zellij_session=name,
            group=None,
        )

        deadline = time.monotonic() + 15
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        pid = int(pid_file.read_text())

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
        assert "error" not in outcome, outcome
        assert outcome["result"]["pane_ids"] == [launch.pane_id]

        panes = zellij_client.load_zellij_panes(name)
        moved_pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert moved_pane["tab_name"] == "project"
        assert not moved_pane.get("exited")
        os.kill(pid, 0)
        assert "preserved-content" in action("dump-screen", "--pane-id", launch.pane_id).stdout
        _assert_workdash_plugin_hidden(zellij_client, name)
        stop.touch()


@pytest.mark.private_zellij_server
def test_move_live_panes_to_group_tab_tab_changes_while_waiting(tmp_path, monkeypatch):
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
        assert "error" not in outcome, outcome
        assert outcome["result"]["pane_ids"] == [launch.pane_id]

        panes = zellij_client.load_zellij_panes(name)
        moved_pane = next(
            pane
            for pane in panes
            if pane.get("id") == int(launch.pane_id.removeprefix("terminal_"))
            and not pane.get("is_plugin")
        )
        assert moved_pane["tab_name"] == "project"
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


@pytest.mark.parametrize("timeout_at", ["listing", "pipe"])
def test_move_plugin_timeout_gives_safe_retry_and_permission_guidance(monkeypatch, timeout_at):
    from workdash import launcher

    def list_panes(*args, **kwargs):
        if timeout_at == "listing":
            raise RuntimeError("listing timed out") from subprocess.TimeoutExpired("list", 1)
        return [{"id": 1, "is_plugin": True}]

    monkeypatch.setattr(launcher, "_read_zellij_panes", list_panes)
    monkeypatch.setattr(launcher, "_resolve_zellij_binary", lambda: "zellij")

    def timed_out(command, **kwargs):
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timed_out)
    with pytest.raises(
        RuntimeError, match=r"Check whether the panes moved.*approve the prompt.*retry"
    ):
        launcher.zellij._move_panes_with_workdash_plugin(
            "session", ["terminal_1"], "2", plugin_id="plugin_1", context="test"
        )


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
            pane, _ = dashboard["launch_legacy_dashboard"]()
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
                "pane_id": None,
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


def _dashboard_startup_environment(tmp_path, sockets, *, listens=()):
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
        f"agents={{'first': AgentConfig(launch='wrong-agent'), 'second': AgentConfig(launch={shlex.join([sys.executable, str(agent)])!r})}}, conversational_agent='second', "
        f"repositories=('owner/repo',), listens={listens!r}, workdir={str(tmp_path)!r}, "
        "todo_repository='test/todos')\n"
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


def dashboard_restart(tmp_path, sockets, *, quit_on_close=False):
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")
    script, env = _dashboard_startup_environment(tmp_path, sockets)
    if quit_on_close:
        Path(env["ZELLIJ_CONFIG_FILE"]).write_text(ZELLIJ_TEST_CONFIG + 'on_force_close "quit"\n')
    address = env["WORKDASH_HOST"]
    name = _session_name_for_address(address)
    clients = []

    def start(*args):
        clients.append(_start_dashboard_terminal(script, env, *args))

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
        plugins = wait_for(
            lambda: _workdash_plugin_panes(json.loads(pane_response())),
            bool,
            "Workdash plugin did not start",
        )
        plugin_id = f"plugin_{plugins[0]['id']}"
        # Zellij routes CLI focus to the last client that sent a key, not the last to attach.
        os.write(clients[-1][1], b"\x1b[24~")  # F12 is unbound.

        def focus_prompt():
            rows = action("list-clients").splitlines()[1:]
            if any(row.split()[1:2] == [plugin_id] for row in rows):
                return True
            action("focus-pane-id", plugin_id, check=False)
            return False

        try:
            wait_for(focus_prompt, bool, "Workdash permission prompt was not focused")
            # After reattach, an implicit dump can read the dashboard instead of the prompt.
            wait_for(
                lambda: action("dump-screen", "--ansi", "--pane-id", plugin_id, check=False),
                lambda text: "asks permission" in text and "workdash.wasm" in text,
                "Workdash permission prompt did not open",
            )
        except pytest.fail.Exception as error:
            pytest.fail(f"{error}\n{action('list-clients', check=False)}\n{pane_response()}")

        def prompt_answered():
            plugins = _workdash_plugin_panes(json.loads(pane_response()))
            if not any(not plugin["is_suppressed"] for plugin in plugins):
                return True
            # Reattach can restore dashboard focus while the prompt is being answered.
            if focus_prompt():
                os.write(clients[-1][1], answer.encode())
            return False

        wait_for(prompt_answered, bool, "Workdash permission prompt was not answered")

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

    def verify_restored_assistant(panes):
        dashboard, _ = panes
        response = wait_for(
            pane_response,
            lambda text: any(p["title"] == "workdash assistant" for p in terminal_panes(text)),
            "assistant was not restored",
        )
        terminal = terminal_panes(response)
        assistant = next(p for p in terminal if p["title"] == "workdash assistant")
        assert assistant["tab_name"] == "dashboard"
        original = next(p for p in terminal if f"terminal_{p['id']}" == dashboard)
        assert original["tab_name"] == "dashboard"
        assert original["pane_y"] < assistant["pane_y"]
        assert {p["id"] for p in terminal if p["tab_name"] == "dashboard"} == {
            original["id"],
            assistant["id"],
        }
        wait_for(
            lambda: (
                (tmp_path / "agent-launches").read_text()
                if (tmp_path / "agent-launches").exists()
                else ""
            ),
            lambda text: "manage Workdash projects" in text,
            "configured assistant did not launch",
        )

    def verify_moved_shell(panes):
        _, shell = panes
        response = wait_for(pane_response, terminal_panes, "could not list panes")
        assert (
            next(p for p in terminal_panes(response) if f"terminal_{p['id']}" == shell)["tab_name"]
            == "user"
        )
        type_in(shell, 'printf "DRAFT:%s\\n" "$draft"', enter=True)
        wait_for(
            lambda: screen(shell),
            lambda text: "DRAFT:work-in-progress" in text.splitlines(),
            "shell lost its work",
        )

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
        assert set(panes) <= {f"terminal_{p['id']}" for p in terminal_panes(response)}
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
        panes = terminal_panes(
            wait_for(
                pane_response,
                lambda text: any(
                    p["id"] == reopened["id"] and p["title"] == "workdash tui"
                    for p in terminal_panes(text)
                ),
                "restarted dashboard was not named",
            )
        )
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
        wait_for(
            pane_response,
            lambda text: any(pane.get("tab_name") == "work" for pane in terminal_panes(text)),
            "work tab did not open",
        )
        type_in(dashboard, "q")
        wait_for(
            lambda: screen(dashboard),
            lambda text: "Ctrl+Q" in text,
            "dashboard did not quit with session-exit guidance",
        )
        action("close-pane", "-p", shell)
        start("--debug")
        reopened, panes = dashboard_pane("--debug")
        panes = terminal_panes(
            wait_for(
                pane_response,
                lambda text: any(
                    p["id"] == reopened["id"] and p["title"] == "workdash tui"
                    for p in terminal_panes(text)
                ),
                "restarted dashboard was not named",
            )
        )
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

    def reattach(panes, *, clients_expected=2):
        wait_for(
            lambda: screen(panes[0]),
            lambda text: "Loaded 0 item(s)." in text,
            "dashboard not ready",
        )
        start()
        wait_for(
            lambda: action("list-clients", check=False),
            lambda text: len(text.splitlines()[1:]) == clients_expected,
            "client did not attach",
        )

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

    try:
        yield {
            "env": env,
            "wait_for": wait_for,
            "approve_plugin": lambda: answer_plugin_prompt("y"),
            "answer_plugin_prompt": answer_plugin_prompt,
            "press_key": lambda key: os.write(clients[-1][1], key),
            "action": action,
            "verify_plugin_prompt_closed": verify_plugin_prompt_closed,
            "close_first_terminal": close_first_terminal,
            "verify_dashboard_and_panes_survived": verify_dashboard_and_panes_survived,
            "verify_agent_layout": verify_agent_layout,
            "verify_restored_assistant": verify_restored_assistant,
            "verify_moved_shell": verify_moved_shell,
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
def test_reattach_moves_live_shell_after_client_attaches(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["approve_plugin"]()
            action = lifecycle["action"]
            before = json.loads(action("list-panes", "--json", "--all"))
            action("focus-pane-id", dashboard, check=False)
            action("new-pane")
            panes = json.loads(action("list-panes", "--json", "--all"))
            old_ids = {p["id"] for p in before if not p["is_plugin"]}
            shell = next(
                f"terminal_{p['id']}"
                for p in panes
                if not p["is_plugin"] and p["id"] not in old_ids
            )
            action("write-chars", "--pane-id", shell, "draft=work-in-progress; echo SHELL_READY")
            action("send-keys", "--pane-id", shell, "Enter")
            lifecycle["wait_for"](
                lambda: action("dump-screen", "--pane-id", shell),
                lambda text: "SHELL_READY" in text.splitlines(),
                "shell not ready",
            )
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)
            lifecycle["wait_for"](
                lambda: json.loads(action("list-panes", "--json", "--all")),
                lambda panes: any(
                    not p["is_plugin"]
                    and f"terminal_{p['id']}" == shell
                    and p["tab_name"] == "user"
                    for p in panes
                ),
                "shell was not moved",
            )
            lifecycle["verify_moved_shell"]((dashboard, shell))
            lifecycle["verify_dashboard_and_agent"]((dashboard, assistant))


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_allows_pending_plugin_permission_to_be_approved(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["close_first_terminal"]((dashboard, assistant))
            # The one-client reattach check must not count the departing client.
            lifecycle["wait_for"](
                lambda: lifecycle["action"]("list-clients"),
                lambda text: not text.splitlines()[1:],
                "first client did not detach from Zellij",
            )
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)
            lifecycle["approve_plugin"]()
            lifecycle["wait_for"](
                lambda: _workdash_plugin_panes(
                    json.loads(lifecycle["action"]("list-panes", "--json", "--all"))
                ),
                lambda plugins: len(plugins) == 1 and plugins[0]["is_suppressed"],
                "plugin permission was not approved",
            )
            lifecycle["verify_dashboard_and_panes_survived"]((dashboard, assistant))


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_restores_renamed_dashboard_without_moving_work(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"]((dashboard, assistant))
            lifecycle["approve_plugin"]()
            action = lifecycle["action"]
            panes = json.loads(action("list-panes", "--json", "--all"))
            tab = next(
                p["tab_id"]
                for p in panes
                if f"terminal_{p['id']}" == dashboard and not p["is_plugin"]
            )
            action("rename-pane", "-p", dashboard, "my dashboard")
            action("rename-tab", "--tab-id", str(tab), "project")
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)

            def placement():
                panes = json.loads(action("list-panes", "--json", "--all"))
                return {f"terminal_{p['id']}": p["tab_name"] for p in panes if not p["is_plugin"]}

            lifecycle["wait_for"](
                placement, lambda p: p.get(dashboard) == "dashboard", "dashboard not restored"
            )
            assert placement()[assistant] == "project"

            def dashboard_assistants():
                panes = json.loads(action("list-panes", "--json", "--all"))
                return [
                    p
                    for p in panes
                    if not p["is_plugin"]
                    and p["title"] == "workdash assistant"
                    and p["tab_name"] == "dashboard"
                    and not p.get("exited")
                ]

            assistants = lifecycle["wait_for"](
                dashboard_assistants, lambda panes: len(panes) == 1, "assistant not restored"
            )
            new_assistant = f"terminal_{assistants[0]['id']}"
            assert new_assistant != assistant
            panes = json.loads(action("list-panes", "--json", "--all"))
            tui = next(
                p for p in panes if not p["is_plugin"] and f"terminal_{p['id']}" == dashboard
            )
            assert tui["title"] == "my dashboard"
            assert tui["pane_y"] < assistants[0]["pane_y"]


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_restores_dashboard_above_existing_assistant(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    repr(str(tmp_path / "agent")), repr(f"{sys.executable} {tmp_path / 'agent'}")
                )
            )
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"]((dashboard, assistant))
            lifecycle["action"]("move-pane", "up", "--pane-id", assistant)

            def positions():
                panes = json.loads(lifecycle["action"]("list-panes", "--json", "--all"))
                return {
                    f"terminal_{pane['id']}": pane["pane_y"]
                    for pane in panes
                    if not pane["is_plugin"]
                }

            assert positions()[assistant] < positions()[dashboard]
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)
            lifecycle["wait_for"](
                positions,
                lambda p: p[dashboard] < p[assistant],
                "dashboard was not restored above the existing assistant",
            )
            launches = (tmp_path / "agent-launches").read_text().splitlines()
            assert launches.count(str(tmp_path)) == 1


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_converges_old_session_to_50_50_split(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    repr(str(tmp_path / "agent")), repr(f"{sys.executable} {tmp_path / 'agent'}")
                )
            )
            # Simulate an old session: remove the swap layout so reattach
            # cannot rely on apply-tiled-swap-layout and must resize directly.
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    "import workdash.launcher as launcher\n"
                    "startup_layout = launcher._zellij_startup_layout\n"
                    "def layout(*args, **kwargs):\n"
                    "    value = startup_layout(*args, **kwargs)\n"
                    "    return value[:value.index('    swap_tiled_layout')] + '}\\n'\n"
                    "launcher._zellij_startup_layout = layout\n"
                    "raise SystemExit(cli.main())",
                )
            )
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"]((dashboard, assistant))
            # Prove the patch applied: the session must lack the swap layout,
            # otherwise reattach could silently succeed via the swap layout.
            assert "swap_tiled_layout" not in lifecycle["action"]("dump-layout")

            def geometry():
                panes = json.loads(lifecycle["action"]("list-panes", "--json", "--all"))
                return {f"terminal_{p['id']}": p for p in panes if not p["is_plugin"]}

            before = geometry()
            assert before[dashboard]["pane_x"] == before[assistant]["pane_x"]
            assert abs(before[dashboard]["pane_rows"] - before[assistant]["pane_rows"]) > 1
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)
            after = lifecycle["wait_for"](
                geometry,
                lambda g: (
                    set(g) == {dashboard, assistant}
                    and abs(g[dashboard]["pane_rows"] - g[assistant]["pane_rows"]) <= 1
                ),
                "dashboard and assistant did not converge to a 50/50 split",
            )
            assert after[dashboard]["pane_y"] < after[assistant]["pane_y"]


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_repairs_side_by_side_dashboard(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    repr(str(tmp_path / "agent")), repr(f"{sys.executable} {tmp_path / 'agent'}")
                )
            )
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    "import workdash.launcher as launcher\n"
                    "startup_layout = launcher._zellij_startup_layout\n"
                    "def layout(*args, **kwargs):\n"
                    "    value = startup_layout(*args, **kwargs)\n"
                    "    return value[:-2] + "
                    + repr(
                        '    swap_tiled_layout name="test-side" {\n'
                        '        tab max_panes=4 { pane split_direction="vertical" { pane; pane; }; }\n'
                        "    }\n}\n"
                    )
                    + "\nlauncher._zellij_startup_layout = layout\n"
                    "raise SystemExit(cli.main())",
                )
            )
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["action"]("apply-tiled-swap-layout", "test-side")

            def positions():
                panes = json.loads(lifecycle["action"]("list-panes", "--json", "--all"))
                return {f"terminal_{pane['id']}": pane for pane in panes if not pane["is_plugin"]}

            before = positions()
            assert before[dashboard]["pane_x"] != before[assistant]["pane_x"]
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)
            after = lifecycle["wait_for"](
                positions,
                lambda p: (
                    set(p) == {dashboard, assistant}
                    and p[dashboard]["pane_x"] == p[assistant]["pane_x"]
                    and p[dashboard]["pane_y"] < p[assistant]["pane_y"]
                ),
                "dashboard was not repaired without replacing panes",
            )
            assert set(after) == set(before)


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_reattach_preserves_legacy_side_by_side_dashboard(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            script = tmp_path / "workdash"
            script.write_text(
                script.read_text().replace(
                    repr(str(tmp_path / "agent")), repr(f"{sys.executable} {tmp_path / 'agent'}")
                )
            )
            script.write_text(
                script.read_text().replace(
                    "raise SystemExit(cli.main())",
                    "import workdash.launcher as launcher\n"
                    "startup_layout = launcher._zellij_startup_layout\n"
                    "def layout(*args, **kwargs):\n"
                    "    value = startup_layout(*args, **kwargs)\n"
                    "    value = value[:value.index('    swap_tiled_layout')] + '}\\n'\n"
                    "    return value.replace('split_direction=\"horizontal\"', "
                    "'split_direction=\"vertical\"')\n"
                    "launcher._zellij_startup_layout = layout\n"
                    "raise SystemExit(cli.main())",
                )
            )
            dashboard, assistant = lifecycle["launch_dashboard"]()

            def positions():
                panes = json.loads(lifecycle["action"]("list-panes", "--json", "--all"))
                return {f"terminal_{pane['id']}": pane for pane in panes if not pane["is_plugin"]}

            lifecycle["action"]("new-tab", "--name", "unrelated-work")
            before = positions()
            assert before[dashboard]["pane_x"] != before[assistant]["pane_x"]
            work = next(pane for pane in before if pane not in (dashboard, assistant))
            assert before[work]["tab_name"] == "unrelated-work"
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant, work), clients_expected=1)
            after = positions()
            assert set(after) == set(before)
            assert after[work]["tab_name"] == "unrelated-work"
            assert after[dashboard]["pane_x"] != after[assistant]["pane_x"]
            assert (tmp_path / "agent-launches").read_text().splitlines().count(str(tmp_path)) == 1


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
def test_reattach_reuses_reserved_title_pane_regardless_of_its_command(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"]((dashboard, assistant))
            lifecycle["approve_plugin"]()
            action = lifecycle["action"]
            panes = json.loads(action("list-panes", "--json", "--all"))
            dashboard_id = next(
                p["id"] for p in panes if f"terminal_{p['id']}" == dashboard and not p["is_plugin"]
            )
            tab = next(p["tab_id"] for p in panes if p["id"] == dashboard_id)
            # Replace the configured assistant with a pane carrying the reserved
            # title but running an unrelated command.
            action("close-pane", "-p", assistant)
            action(
                "new-pane",
                "--tab-id",
                str(tab),
                "--name",
                "workdash assistant",
                "--",
                "/bin/sh",
                "-ic",
                "sleep 120",
            )
            lifecycle["wait_for"](
                lambda: json.loads(action("list-panes", "--json", "--all")),
                lambda panes: any(
                    not p["is_plugin"]
                    and p.get("title") == "workdash assistant"
                    and p.get("tab_name") == "dashboard"
                    and not p.get("exited")
                    and f"terminal_{p['id']}" != assistant
                    for p in panes
                ),
                "replacement assistant pane did not start",
            )
            replacement = next(
                f"terminal_{p['id']}"
                for p in json.loads(action("list-panes", "--json", "--all"))
                if not p["is_plugin"]
                and p.get("title") == "workdash assistant"
                and f"terminal_{p['id']}" != assistant
            )
            lifecycle["close_first_terminal"]((dashboard, assistant))
            lifecycle["reattach"]((dashboard, assistant), clients_expected=1)

            # The running reserved-title pane is reused as-is; no second
            # assistant is launched even though its command differs.
            panes = json.loads(action("list-panes", "--json", "--all"))
            assistants = [
                p
                for p in panes
                if not p["is_plugin"]
                and p.get("title") == "workdash assistant"
                and p.get("tab_name") == "dashboard"
                and not p.get("exited")
            ]
            assert len(assistants) == 1, panes
            assert f"terminal_{assistants[0]['id']}" == replacement
            launches = (tmp_path / "agent-launches").read_text().splitlines()
            assert launches.count(str(tmp_path)) == 1
            tab_panes = {
                p["id"] for p in panes if not p["is_plugin"] and p.get("tab_name") == "dashboard"
            }
            assert tab_panes == {dashboard_id, assistants[0]["id"]}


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
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [sys.executable, str(wrapper)], env=env, stdin=slave, stdout=slave, stderr=slave
        )
        os.close(slave)
        output = bytearray()

        def drain():
            with suppress(OSError):
                while data := os.read(master, 65536):
                    output.extend(data)

        reader = threading.Thread(target=drain)
        reader.start()
        try:
            deadline = time.monotonic() + 15
            client = WorkdashControlClient(address)
            while time.monotonic() < deadline:
                try:
                    result = client.request("info")
                    break
                except WorkdashControlError:
                    time.sleep(0.1)
            else:
                pytest.fail(f"dashboard did not listen on {address}: {output[-4000:]!r}")
            assert received.read_text() == address
            assert result["session"] == name
            deadline = time.monotonic() + 10
            while len(_workdash_plugin_panes(zellij_client.load_zellij_panes(name))) != 1:
                assert time.monotonic() < deadline, "restart did not load the Workdash plugin"
                time.sleep(0.1)
        finally:
            # Detach the test client without stopping the session under test.
            os.write(master, b"\x0fd")
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.terminate()
                process.wait(timeout=10)
            reader.join(5)
            os.close(master)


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
        "raise SystemExit(cli.main(['--persistent-pane']))\n"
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

    def attach(*, refresh=False):
        nonlocal returning_fd
        args = ["-m", "workdash"]
        if refresh or new_last_input:
            args.append("--refresh")
        child, returning_fd = start_terminal(returning_output, sys.executable, *args)
        sessions.append((name, child, returning_fd))
        deadline = time.monotonic() + 10
        while b"Attaching..." not in returning_output:
            assert time.monotonic() < deadline, (
                f"attach did not start: {returning_output[-3000:]!r}"
            )
            time.sleep(0.01)
        return returning_output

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
        # The returning PTY's rendered dashboard identifies the client, unlike
        # list-clients, which also briefly includes action-command clients.
        deadline = time.monotonic() + 10
        marker = (
            f"\x1b]0;{name} | workdash tui\x07".encode() if last_detach else b"Loaded 0 item(s)."
        )
        while marker not in returning_output:
            assert time.monotonic() < deadline, (
                f"dashboard not rendered: {returning_output[-3000:]!r}"
            )
            time.sleep(0.01)
        os.write(returning_fd, b"/")

    def verify_original_dashboard():
        wait_for_screen(dashboard_pane, "(Enter to confirm, Esc to cancel)")
        os.write(returning_fd, b"uniquefilterproof")
        wait_for_screen(dashboard_pane, "uniquefilterproof")
        os.write(returning_fd, b"\x1b")
        live_panes = wait_for(bool)
        assert [p["id"] for p in live_panes if p["title"] == "workdash tui"] == [pane["id"]]

    def verify_shell_draft():
        shell_command('printf "DRAFT:%s\\n" "$draft"')
        wait_for_screen(work_pane, "DRAFT:work-in-progress", seconds=5, whole_line=True)

    def verify_focus_and_input():
        press_filter()
        verify_original_dashboard()

    returning_fd = None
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
        records = tmp_path / "home" / ".config" / "workdash" / "sessions"
        deadline = time.monotonic() + 20
        while (record := next(records.rglob(f"{name}.json"), None)) is None:
            assert time.monotonic() < deadline, f"dashboard did not start: {output[-4000:]!r}"
            time.sleep(0.1)
        pane = next(
            p for p in panes if not p["is_plugin"] and p["id"] == (1 if duplicate_tab else 0)
        )
        action("rename-tab", "dashboard")
        action("rename-pane", "--pane-id", f"terminal_{pane['id']}", "workdash tui")
        _approve_workdash_plugin(action)
        action("focus-pane-id", f"terminal_{pane['id']}")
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
def test_attach_presents_dashboard_with_existing_client(tmp_path, attempt, has_pane, duplicate_tab):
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


@pytest.mark.private_zellij_server
def test_assistant_pane_retained_without_command_observation(monkeypatch):
    from workdash import launcher

    with private_live_zellij_session(monkeypatch) as session:
        subprocess.run(
            [
                "zellij",
                "--session",
                session,
                "action",
                "new-pane",
                "--name",
                "workdash assistant",
                "--",
                "/bin/sh",
                "-ic",
                "sleep 60",
            ],
            check=True,
            capture_output=True,
            timeout=5,
        )
        deadline = time.monotonic() + 10
        pane = None
        while time.monotonic() < deadline:
            panes = launcher._read_zellij_panes(session)
            pane = next((p for p in panes if p.get("title") == "workdash assistant"), None)
            if pane and not pane.get("exited"):
                break
            time.sleep(0.1)
        assert pane, panes
        # A live pane titled exactly "workdash assistant" is retained without
        # inspecting the command it runs.
        moving, retained = launcher.Zellij._classify_and_close_stale_panes(
            session, [pane], None, None
        )
        assert moving == []
        assert retained is pane


@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_restart_restores_missing_assistant(tmp_path):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["verify_agent_layout"]((dashboard, assistant))
            lifecycle["action"]("new-tab", "--name", "work")
            lifecycle["action"]("close-pane", "-p", assistant)
            reopened, _, _ = lifecycle["reopen_dashboard"]((dashboard, assistant))
            lifecycle["verify_restored_assistant"]((reopened, assistant))


@pytest.mark.private_zellij_server
@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
def test_second_client_attaches_and_preserves_existing_work(tmp_path, monkeypatch):
    with _private_zellij_env(monkeypatch), running_dashboard_return(tmp_path) as dashboard:
        dashboard["leave_draft"]()
        dashboard["attach"]()
        dashboard["verify_focus_and_input"]()
        dashboard["verify_shell_draft"]()


@pytest.mark.private_zellij_server
@pytest.mark.skipif(shutil.which("zellij") is None, reason="Zellij is not installed")
@pytest.mark.parametrize("quit_first", [False, True])
def test_start_from_work_tab_restores_and_presents_dashboard(tmp_path, quit_first):
    with _private_socket_dir() as sockets:
        for lifecycle in dashboard_restart(tmp_path, sockets):
            dashboard, assistant = lifecycle["launch_dashboard"]()
            lifecycle["action"]("new-tab", "--name", "work")
            work = lifecycle["wait_for"](
                lambda: json.loads(lifecycle["action"]("list-panes", "--json", "--all")),
                lambda panes: any(p["tab_name"] == "work" and not p["is_plugin"] for p in panes),
                "work pane missing",
            )
            work_id = f"terminal_{next(p['id'] for p in work if p['tab_name'] == 'work' and not p['is_plugin'])}"
            lifecycle["action"]("write-chars", "--pane-id", work_id, "draft=work-in-progress")
            lifecycle["action"]("send-keys", "--pane-id", work_id, "Enter")
            lifecycle["action"]("close-pane", "-p", assistant)
            if quit_first:
                lifecycle["action"]("write-chars", "--pane-id", dashboard, "q")
                lifecycle["wait_for"](
                    lambda: lifecycle["action"]("dump-screen", "--pane-id", dashboard),
                    lambda text: "Ctrl+Q" in text,
                    "dashboard did not quit",
                )
            lifecycle["action"]("focus-pane-id", work_id)
            lifecycle["action"]("write-chars", "--pane-id", work_id, "workdash")
            lifecycle["action"]("send-keys", "--pane-id", work_id, "Enter")
            panes = lifecycle["wait_for"](
                lambda: json.loads(lifecycle["action"]("list-panes", "--json", "--all")),
                lambda panes: (
                    any(p["title"] == "workdash assistant" and not p["is_held"] for p in panes)
                    and any(
                        p["title"] == "workdash tui"
                        and p["tab_name"] == "dashboard"
                        and not p["is_held"]
                        and (not quit_first or f"terminal_{p['id']}" != dashboard)
                        for p in panes
                    )
                ),
                "dashboard and assistant were not restored",
            )
            reopened = next(
                f"terminal_{p['id']}"
                for p in panes
                if p["title"] == "workdash tui"
                and p["tab_name"] == "dashboard"
                and not p["is_held"]
            )
            lifecycle["verify_restored_assistant"]((reopened, assistant))
            lifecycle["wait_for"](
                lambda: lifecycle["action"]("list-clients"),
                lambda text: any(
                    line.split()[1:2]
                    in [[f"terminal_{p['id']}"] for p in panes if p["tab_name"] == "dashboard"]
                    for line in text.splitlines()[1:]
                ),
                "dashboard was not presented",
            )
            lifecycle["action"](
                "write-chars", "--pane-id", work_id, 'printf "DRAFT:%s\\n" "$draft"'
            )
            lifecycle["action"]("send-keys", "--pane-id", work_id, "Enter")
            lifecycle["wait_for"](
                lambda: lifecycle["action"]("dump-screen", "--pane-id", work_id),
                lambda text: any(
                    line.endswith("DRAFT:work-in-progress") for line in text.splitlines()
                ),
                "work shell did not survive",
            )
