"""Shared fixtures for the whole test suite."""

from __future__ import annotations

import asyncio
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from wsgiref.simple_server import WSGIServer

import pytest


@pytest.fixture(autouse=True)
def _fast_http_server_shutdown(monkeypatch):
    """Avoid waiting up to half a second for idle test servers to stop."""
    serve_forever = WSGIServer.serve_forever

    def serve_with_short_poll(server, poll_interval=0.01):
        return serve_forever(server, poll_interval=poll_interval)

    monkeypatch.setattr(WSGIServer, "serve_forever", serve_with_short_poll)


@pytest.fixture(scope="session", autouse=True)
def shared_zellij_server():
    """One Zellij socket dir for the whole pytest session, with a single server.

    The directory name embeds the pid and, under pytest-xdist, the worker id, so
    every worker process automatically gets its own server without the suite
    depending on the xdist plugin. Each test keeps its own uniquely-named Zellij
    session inside the shared dir and cleans up only its own sessions; teardown
    here deletes leftover sessions and kills the server under this dir.
    """
    worker = os.environ.get("PYTEST_XDIST_WORKER")
    prefix = f"wd-z{os.getpid()}-" + (f"{worker}-" if worker else "")
    socket_dir = tempfile.mkdtemp(prefix=prefix, dir="/tmp")
    previous_socket_dir = os.environ.get("ZELLIJ_SOCKET_DIR")
    removed = {
        key: os.environ.pop(key)
        for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID")
        if key in os.environ
    }
    os.environ["ZELLIJ_SOCKET_DIR"] = socket_dir
    try:
        yield socket_dir
    finally:
        os.environ.pop("ZELLIJ_SOCKET_DIR", None)
        if previous_socket_dir is not None:
            os.environ["ZELLIJ_SOCKET_DIR"] = previous_socket_dir
        os.environ.update(removed)
        _teardown_shared_zellij_server(socket_dir)


def _teardown_shared_zellij_server(socket_dir):
    zellij = shutil.which("zellij")
    contract_dir = Path(socket_dir) / "contract_version_1"
    sessions = (
        sorted(path.name for path in contract_dir.iterdir() if path.is_socket())
        if contract_dir.is_dir()
        else []
    )
    if zellij is not None and sessions:
        from test_zellij_integration import _kill_and_verify_owned_processes, _session_processes

        env = {**os.environ, "ZELLIJ_SOCKET_DIR": socket_dir}
        owned = _session_processes(zellij, env, {name: set() for name in sessions})
        for name in sessions:
            with suppress(subprocess.TimeoutExpired):
                subprocess.run(
                    [zellij, "delete-session", "--force", name],
                    env=env,
                    capture_output=True,
                    timeout=5,
                    start_new_session=True,
                )
        owned.update(_session_processes(zellij, env, {name: set() for name in sessions}))
        with suppress(AssertionError, subprocess.TimeoutExpired):
            _kill_and_verify_owned_processes(owned)
    shutil.rmtree(socket_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _server_log_in_tmp_path(tmp_path, monkeypatch):
    """Keep server starts in tests away from the developer's own diagnostic log."""

    monkeypatch.setattr("workdash.control.SERVER_LOG_PATH", tmp_path / "workdash.log")


@pytest.fixture(autouse=True)
def _not_inside_zellij(monkeypatch):
    """Keep the suite independent of the Zellij pane pytest itself runs in."""

    for key in ("ZELLIJ", "ZELLIJ_SESSION_NAME", "ZELLIJ_PANE_ID"):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _restore_workdash_host():
    """Restore WORKDASH_HOST around every test.

    Startup writes the resolved address into os.environ directly (that is how the
    Zellij session and its panes inherit it), and monkeypatch records no undo for a
    key that is absent, so snapshot and restore it explicitly.
    """
    missing = object()
    original = os.environ.get("WORKDASH_HOST", missing)
    yield
    if original is missing:
        os.environ.pop("WORKDASH_HOST", None)
    else:
        os.environ["WORKDASH_HOST"] = original


@pytest.fixture(autouse=True)
def _dashboard_records_in_tmp_path(tmp_path, monkeypatch):
    """Keep dashboard session records away from the developer's own config directory."""

    monkeypatch.setattr("workdash.dashboard_record.SESSIONS_DIR", tmp_path / "sessions")


@pytest.fixture(autouse=True)
def _no_answering_dashboard(monkeypatch):
    """Keep dashboard startup from probing a dashboard that may run on this machine."""

    monkeypatch.setattr("workdash.control.probe_dashboard_session", lambda address, **_kwargs: None)


@pytest.fixture
def fake_branch_gh(monkeypatch):
    """Let branch lookups share a command stub with the synchronous gh calls in these tests."""

    async def spawn(*command, stdout, stderr, **kwargs):
        command = list(command)
        try:
            result = subprocess.run(command, check=True, capture_output=True, text=True)
        except subprocess.CalledProcessError as error:
            result = error
        stdout.write((result.stdout or "").encode())
        stderr.write((result.stderr or "").encode())
        return Mock(wait=AsyncMock(return_value=result.returncode))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)


@pytest.fixture
def quit_branchdiff_in_zellij(tmp_path, monkeypatch):
    """Drive branchdiff in a private Zellij session with a slow GitHub lookup."""
    zellij = shutil.which("zellij")
    if zellij is None:
        pytest.skip("Zellij is not installed")

    from test_zellij_integration import _SHELL_READY, private_live_zellij_session

    def quit_while_loading(repo, *, refresh=False):
        src = Path(__file__).resolve().parents[1] / "src"
        monkeypatch.setenv("PYTHONPATH", str(src))
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
        monkeypatch.setenv("COLORTERM", "truecolor")
        if refresh:
            lookup = [
                "pr",
                "view",
                "7",
                "--repo",
                "owner/repo",
                "--json",
                "number,title,url,state,isDraft",
            ]
        else:
            lookup = [
                "api",
                "-X",
                "GET",
                "repos/owner/repo/pulls",
                "-f",
                "state=open",
                "-f",
                "head=owner:feature",
                "-F",
                "per_page=1",
            ]
        slow_call = "metadata" if refresh else "graphql"
        pid_path = tmp_path / "slow-gh-pid"
        stall = tmp_path / "stall-gh"
        gh = bin_dir / "gh"
        gh.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys, time\n"
            "from pathlib import Path\n"
            f"pid_path = Path({str(pid_path)!r})\n"
            f"stall = Path({str(stall)!r})\n"
            "args = sys.argv[1:]\n"
            f"if args == {lookup!r}:\n"
            "    call = 'metadata'\n"
            "    payload = dict(number=7, title='A long PR title ' * 10, state='OPEN', "
            "url='https://github.com/owner/repo/pull/7')\n"
            "    if args[0] == 'api':\n"
            "        payload['html_url'] = payload.pop('url')\n"
            "        payload['state'] = 'open'\n"
            "        payload = [payload]\n"
            "elif args[:3] == ['api', 'graphql', '-f']:\n"
            '    assert \'owner: "owner", name: "repo"\' in args[-1], args\n'
            "    assert 'pullRequest(number: 7)' in args[-1], args\n"
            "    call = 'graphql'\n"
            "    payload = dict(data=dict(repository=dict(pullRequest="
            "dict(closingIssuesReferences=dict(nodes=[])))))\n"
            "else:\n"
            "    sys.exit(f'Unexpected gh invocation: {args}')\n"
            f"if call == {slow_call!r} and stall.exists():\n"
            "    ready = pid_path.with_suffix('.tmp')\n"
            "    ready.write_text(str(os.getpid()))\n"
            "    ready.replace(pid_path)\n"
            "    time.sleep(8)\n"
            "print(json.dumps(payload))\n"
        )
        gh.chmod(0o755)
        if not refresh:
            stall.touch()

        with private_live_zellij_session(monkeypatch, width=82) as name:

            def action(*args):
                return subprocess.run(
                    [zellij, "-s", name, "action", *args],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=3,
                ).stdout

            def wait_for(read, predicate, *, timeout=4):
                deadline = time.monotonic() + timeout
                while True:
                    value = read()
                    if predicate(value):
                        return value
                    assert time.monotonic() < deadline, value
                    time.sleep(0.05)

            action("new-pane", "--direction", "right", "--cwd", str(repo), "--", "/bin/sh")

            def dump():
                return action("dump-screen")

            def panes():
                return {
                    pane["id"]: pane["is_fullscreen"]
                    for pane in json.loads(action("list-panes", "--json"))
                    if not pane["is_plugin"]
                }

            wait_for(dump, lambda screen: _SHELL_READY.strip() in screen)
            tiled = panes()
            assert len(tiled) == 2 and not any(tiled.values()), tiled
            args = [sys.executable, "-m", "workdash", "branchdiff"]
            if refresh:
                args += ["main", "--pull-request", "owner/repo#7"]
            command = shlex.join(args)
            action("write-chars", f"{command} && printf 'returned-%s\\n' to-shell")
            action("write", "13")
            wait_for(dump, lambda screen: "new renderer" in screen)
            if refresh:
                screen = wait_for(dump, lambda screen: "PR #7 OPEN" in screen)
                rows = screen.splitlines()
                index = next(i for i, row in enumerate(rows) if "branch: feature" in row)
                assert "PR #7 OPEN" in rows[index + 1] and "…" in rows[index + 1]
                assert "Changed Files" in rows[index + 2], screen
                assert "https://github.com/owner/repo/pull/7" not in screen

                stall.touch()
                action("write-chars", "r")
            gh_pid = int(wait_for(lambda: pid_path.read_text() if pid_path.exists() else "", bool))
            fullscreen = any(panes().values())
            os.kill(gh_pid, 0)
            started = time.monotonic()
            action("write-chars", "q")
            wait_for(dump, lambda screen: "returned-to-shell" in screen, timeout=2)
            assert time.monotonic() - started < 2, "branchdiff did not return promptly"
            with pytest.raises(ProcessLookupError):
                os.kill(gh_pid, 0)
            return fullscreen, panes() == tiled

    return quit_while_loading
